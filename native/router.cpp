// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Translation unit 4 of 4: detailed routing, and everything that works on exact copper.
//
// Includes geometry.hpp (and with it engine.hpp) at the top. Near the end, after Evaluator and
// the functions around it and still inside namespace pcbdc::native, it includes six files in
// this order: packages.hpp, package_access.hpp, cleanup.hpp, polish.hpp, local_repair.hpp,
// planes.hpp. They are not standalone headers: each uses Evaluator, RouteState, Connectivity,
// audit_connectivity and the files included before it, and none includes what it needs.
// The exported functions come last because they call into all of them.
//
// Copper is a list of pcbdc_copper records (tracks and vias). A piece may be laid only if the
// exact clearance test Evaluator::clear accepts it against the board, the pads and all copper
// already laid; everything in this file and in the six files goes through that one test.
//
// Parts, in order:
//   1. Copper basics: copper_conflict, CopperGrid (index of copper), Connectivity, RouteState,
//      copper_contact, copper_pad_contact
//   2. Connectivity audit: audit_connectivity; copper_key; plane helpers
//   3. Repair contract: validate, preserved, save and restore
//   4. Digests and persistence: routing_hash ... save_routing, restore_routing
//   5. Search workspace: NodeKey, SearchLabel, Workspace (labels and heap of the maze search)
//   6. struct Evaluator, the router (its sections are listed at the struct)
//   7. ExactPlanGeometry (the router's tests offered to the planners), revalidate_checked_seed,
//      planning_seed, routing_report
//   8. The six included files
//   9. Exported functions
#include "geometry.hpp"
#include <deque>
#include <functional>
#include <map>
#include <optional>
#include <numeric>
#include <set>

namespace pcbdc::native {
namespace geo = geometry;
constexpr uint32_t none = UINT32_MAX;
// ---- Part 1: copper basics ----
// copper_conflict: true when two pieces of copper violate clearance or drill spacing. Used
// where no Evaluator is at hand (planners, conflict graphs); the router itself uses
// Evaluator::clear, which applies the same rules.
bool copper_conflict(const Database &db, const pcbdc_copper &a,
                     const pcbdc_copper &b) {
  if (!(a.layers & b.layers))
    return false;
  if (a.net == b.net && !(a.drill_nm && b.drill_nm))
    return false;
  if (a.net == b.net && a.x1 == b.x1 && a.y1 == b.y1)
    return false;
  auto rules = db.design->rules();
  const auto gap =
      std::max(db.design->nets()->Get(uint32_t(a.net))->clearance_nm(),
               db.design->nets()->Get(uint32_t(b.net))->clearance_nm());
  int64_t reach = (a.width_nm + b.width_nm + 1) / 2 + gap + 2;
  if (a.drill_nm && b.drill_nm)
    reach = std::max(reach, (a.drill_nm + b.drill_nm + 1) / 2 +
        std::max(rules->hole_clearance_nm(), rules->pad_hole_clearance_nm()) + 2);
  // Cheap bounding-box rejection per pair of segments, drill spacing included. The bounds of
  // whole paths overlap often; most single segments are still too far apart to interact.
  if (std::max(a.x1, a.x2) + reach < std::min(b.x1, b.x2) ||
      std::max(b.x1, b.x2) + reach < std::min(a.x1, a.x2) ||
      std::max(a.y1, a.y2) + reach < std::min(b.y1, b.y2) ||
      std::max(b.y1, b.y2) + reach < std::min(a.y1, a.y2))
    return false;
  const auto distance = geo::segment_distance(
      {geo::Real(a.x1), geo::Real(a.y1)}, {geo::Real(a.x2), geo::Real(a.y2)},
      {geo::Real(b.x1), geo::Real(b.y1)}, {geo::Real(b.x2), geo::Real(b.y2)});
  if (a.drill_nm && b.drill_nm &&
      distance < geo::square(geo::Real(a.drill_nm + b.drill_nm) / 2 +
                             std::max(rules->hole_clearance_nm(),
                                      rules->pad_hole_clearance_nm()) +
                             2))
    return true;
  return a.net != b.net &&
         distance <
             geo::square(geo::Real(a.width_nm + b.width_nm) / 2 + gap + 2);
}
// Index of copper by 1 mm cell and layer, for finding what lies near a new piece. Pages of
// cells are shared between copies and cloned on write, so copying a RouteState is cheap.
struct CopperGrid {
  static constexpr int64_t pitch = 1'000'000;
  struct GridPage {
    std::array<std::shared_ptr<std::vector<uint32_t>>, 64> cells;
  };
  int64_t x0 = 0, y0 = 0;
  uint32_t nx = 0, ny = 0, nl = 0;
  uint64_t entries = 0;
  std::vector<std::shared_ptr<GridPage>> pages;
  explicit CopperGrid(const Database &db) {
    auto polygon = db.design->outline()->vertices();
    int64_t x1 = coordinate_limit, y1 = x1, x2 = -x1, y2 = -x1;
    for (auto p : *polygon) {
      x1 = std::min(x1, p->x());
      x2 = std::max(x2, p->x());
      y1 = std::min(y1, p->y());
      y2 = std::max(y2, p->y());
    }
    x0 = x1 - pitch;
    y0 = y1 - pitch;
    nx = static_cast<uint32_t>((x2 - x0) / pitch + 2);
    ny = static_cast<uint32_t>((y2 - y0) / pitch + 2);
    nl = db.design->layers()->size();
    const uint64_t cells = uint64_t(nx) * ny * nl;
    require(cells <= 2'000'000, "Routing tile memory budget exceeded");
    pages.resize((cells + 63) / 64);
  }
  template <class Function>
  void cells(const Bounds &b, uint32_t layers, Function function) const {
    const auto a = std::clamp<int64_t>((b.x1 - x0) / pitch, 0, nx - 1),
               c = std::clamp<int64_t>((b.x2 - x0) / pitch, 0, nx - 1);
    const auto d = std::clamp<int64_t>((b.y1 - y0) / pitch, 0, ny - 1),
               e = std::clamp<int64_t>((b.y2 - y0) / pitch, 0, ny - 1);
    for (uint32_t l = 0; l < nl; ++l)
      if (layers & (uint32_t(1) << l))
        for (auto y = d; y <= e; ++y)
          for (auto x = a; x <= c; ++x)
            function(static_cast<size_t>((uint64_t(l) * ny + uint64_t(y)) * nx +
                                         uint64_t(x)));
  }
  void insert(const pcbdc_copper &copper, uint32_t index) {
    const auto r = (copper.width_nm + 1) / 2;
    std::vector<size_t> touched;
    // Walk the segment rather than inserting its entire diagonal bounding box.
    // The neighboring-cell halo conservatively covers width and corner
    // crossings.
    const auto span = std::max(std::abs(copper.x2 - copper.x1),
                               std::abs(copper.y2 - copper.y1));
    const auto samples = std::max<int64_t>(1, (span + pitch - 1) / pitch);
    require(samples <= 2'000'000, "Copper indexing traversal budget exceeded");
    const auto halo = r + pitch;
    for (int64_t step = 0; step <= samples; ++step) {
      const auto t = static_cast<long double>(step) / samples;
      const auto x = copper.x1 + std::llround(t * (copper.x2 - copper.x1)),
                 y = copper.y1 + std::llround(t * (copper.y2 - copper.y1));
      cells({x - halo, y - halo, x + halo, y + halo}, copper.layers,
            [&](size_t i) { touched.push_back(i); });
      require(touched.size() <= 2'000'000,
              "Copper indexing scratch budget exceeded");
    }
    std::sort(touched.begin(), touched.end());
    touched.erase(std::unique(touched.begin(), touched.end()), touched.end());
    for (auto i : touched) {
      require(++entries <= 8'000'000,
              "Copper occupancy memory budget exceeded");
      auto &p = pages[i / 64];
      if (!p)
        p = std::make_shared<GridPage>();
      else if (p.use_count() > 1)
        p = std::make_shared<GridPage>(*p);
      auto &cell = p->cells[i % 64];
      if (!cell)
        cell = std::make_shared<std::vector<uint32_t>>();
      else if (cell.use_count() > 1)
        cell = std::make_shared<std::vector<uint32_t>>(*cell);
      cell->push_back(index);
    }
  }
};
// Result of the contact audit: per net, the groups of pads joined by copper.
struct Connectivity {
  bool verified = false;
  std::string reason = "not-audited";
  std::vector<std::pair<uint32_t, std::vector<uint32_t>>> groups;
  std::vector<uint32_t> components; // pads followed by exact copper objects
  uint32_t unresolved_pads = 0, unresolved_groups = 0;
  uint64_t pairs = 0;
  double seconds = 0;
};
// The routing of a candidate: copper, its index, the audit, per-pad flags, and the counters and
// keys of the evaluation that produced it. Immutable once stored in a candidate.
struct RouteState {
  std::shared_ptr<const Connectivity> connectivity;
  std::string evaluator_key = PCBDC_BUILD_FINGERPRINT;
  std::string pose_digest;
  std::string evaluation_key;
  std::string guide_key, detail_report = "{}";
  std::vector<pcbdc_copper> copper;
  // plane_access: the pad has copper that reaches its plane's layer (a tap). It says nothing
  // about the filled plane being connected. Kept with the copper so that a later evaluation
  // does not lay a second tap, and dropped together with the copper of that net.
  std::vector<uint8_t> connected, attempted, plane_access;
  std::vector<uint32_t> roots;
  CopperGrid index;
  uint64_t expansions = 0, predicates = 0, patterns = 0, searches = 0,
           inherited = 0;
  uint64_t invalidated = 0;
  uint32_t flags = 0, dirty_regions = 0;
  std::vector<uint32_t> invalidated_nets;
  uint64_t pad_tests = 0, copper_tests = 0;
  uint64_t workspace_bytes = 0;
  bool workspace_reused = false;
  uint64_t access_choices = 0, access_search_nodes = 0, access_losses = 0;
  uint32_t access_groups = 0, access_groups_complete = 0, access_deficits = 0;
  double access_s = 0;
  std::string reuse_reason = "no-prior-routing";
  double elapsed_s = 0;
  std::string termination = "not-started";
  pcbdc_route_options policy{};
  explicit RouteState(const Candidate &candidate)
      : pose_digest(candidate.pose_digest()),
        connected(candidate.db->design->pads()->size()),
        attempted(connected.size()), plane_access(connected.size()),
        roots(candidate.db->design->nets()->size(), none),
        index(*candidate.db) {}
};
bool copper_contact(const pcbdc_copper &a, const pcbdc_copper &b) {
  return a.net == b.net && (a.layers & b.layers) &&
         geo::segment_distance(geo::point({a.x1,a.y1}), geo::point({a.x2,a.y2}),
                               geo::point({b.x1,b.y1}), geo::point({b.x2,b.y2})) <=
             geo::square(std::max(geo::Real(0), geo::Real(a.width_nm+b.width_nm)/2-2));
}
bool copper_pad_contact(const Candidate &c, uint32_t id, const pcbdc_copper &metal) {
  auto raw=c.db->design->pads()->Get(id);
  auto page=c.spatial(raw->component()/page_size);
  const auto &p=page->prepared[id-page->first_pad];
  if (p.net!=metal.net || !(p.layers&metal.layers) || p.nonplated) return false;
  auto local=[&](geo::Point at,bool drill=false) {
    auto x=at.x-(drill?p.drill_x:p.x), y=at.y-(drill?p.drill_y:p.y);
    return geo::Point{p.cs*x-p.sn*y,p.sn*x+p.cs*y};
  };
  const auto a=geo::point({metal.x1,metal.y1}), b=geo::point({metal.x2,metal.y2});
  const auto radius=geo::Real(metal.width_nm)/2;
  if (geo::segment_rectangle(local(a),local(b),p.hx-p.corner,p.hy-p.corner)>
      geo::square(std::max(geo::Real(0),radius+p.corner-2))) return false;
  if (p.drill_radius>radius+2) {
    bool inside=true;
    for (auto at:{a,b}) {
      auto q=local(at,true);
      inside &= geo::segment_rectangle(q,q,p.drill_hx-p.drill_radius,p.drill_hy-p.drill_radius)<
                geo::square(p.drill_radius-radius-2);
    }
    if (inside) return false;
  }
  return true;
}
// ---- Part 2: connectivity audit ----
// Exact contact graph of pads and copper (union-find over every touching pair), independent of
// how the copper was made. Fills Connectivity: groups per net, and how many pads and groups are
// still open. Filled planes are not modelled; plane nets are judged by their taps elsewhere.
std::shared_ptr<Connectivity>
audit_connectivity(const Candidate &candidate, const RouteState &state,
                   bool no_cache, const pcbdc_cancel *cancel = nullptr,
                   std::vector<std::pair<uint32_t, uint32_t>> *witness_edges = nullptr,
                   bool all_contacts = false) {
  auto result = std::make_shared<Connectivity>();
  const auto started = std::chrono::steady_clock::now();
  const auto d = candidate.db->design;
  const auto np = d->pads()->size(),
             nc = static_cast<uint32_t>(state.copper.size());
  std::vector<uint32_t> parent(size_t(np) + nc);
  std::iota(parent.begin(), parent.end(), 0);
  auto root = [&](uint32_t n) {
    while (parent[n] != n) {
      parent[n] = parent[parent[n]];
      n = parent[n];
    }
    return n;
  };
  auto join = [&](uint32_t a, uint32_t b) {
    const auto contact = std::pair{a, b};
    a = root(a);
    b = root(b);
    if (witness_edges && (all_contacts || a != b))
      witness_edges->push_back(contact);
    if (a != b) {
      parent[b] = a;
    }
  };
  auto check = [&] {
    ++result->pairs;
    if (cancel && cancel->requested.load(std::memory_order_relaxed)) {
      result->reason = "cancelled";
      return false;
    }
    if (result->pairs > 8'000'000 ||
        std::chrono::steady_clock::now() - started > std::chrono::seconds(5)) {
      result->reason = "audit-budget";
      return false;
    }
    return true;
  };
  std::vector<SpatialIndex::PreparedPad> pads;
  std::vector<Bounds> bounds(np);
  for (size_t page = 0; page < candidate.pages.size(); ++page) {
    auto index = candidate.spatial(page);
    pads.insert(pads.end(), index->prepared.begin(), index->prepared.end());
    for (const auto &e : index->entries)
      bounds[e.pad] = e.bounds;
  }
  auto local = [](const auto &p, geo::Point a, bool drill = false) {
    auto x = a.x - (drill ? p.drill_x : p.x),
         y = a.y - (drill ? p.drill_y : p.y);
    return geo::Point{p.cs * x - p.sn * y, p.sn * x + p.cs * y};
  };
  auto rectangle = [](const auto &p) {
    std::vector<geo::Point> v;
    auto hx = p.hx - p.corner, hy = p.hy - p.corner;
    for (auto q : std::array<geo::Point, 4>{
             {{-hx, -hy}, {hx, -hy}, {hx, hy}, {-hx, hy}}})
      v.push_back(
          {p.x + p.cs * q.x + p.sn * q.y, p.y - p.sn * q.x + p.cs * q.y});
    return v;
  };
  auto inside_drill = [&](const auto &pad, const std::vector<geo::Point> &shape,
                          geo::Real radius) {
    if (pad.drill_radius <= radius + 2)
      return false;
    for (auto p : shape) {
      auto at = local(pad, p, true);
      if (geo::segment_rectangle(at, at, pad.drill_hx - pad.drill_radius,
                                 pad.drill_hy - pad.drill_radius) >=
          geo::square(pad.drill_radius - radius - 2))
        return false;
    }
    return true;
  };
  std::vector<uint32_t> hits(np);
  for (uint32_t a = 0; a < np; ++a) {
    if (pads[a].net < 0 || pads[a].nonplated)
      continue;
    size_t count = 0;
    if (no_cache) {
      count = np;
      std::iota(hits.begin(), hits.end(), 0);
    } else
      count = candidate.query(bounds[a], pads[a].layers, hits.data());
    for (size_t k = 0; k < count; ++k) {
      auto b = hits[k];
      if (b >= a || pads[b].net != pads[a].net ||
          !(pads[a].layers & pads[b].layers) || pads[b].nonplated)
        continue;
      if (!check())
        goto done;
      auto av = rectangle(pads[a]), bv = rectangle(pads[b]);
      auto distance = std::numeric_limits<geo::Real>::infinity();
      for (size_t i = 0; i < 4; ++i)
        distance = std::min(distance,
                            geo::polygon_distance(av[i], av[(i + 1) % 4], bv));
      if (distance <= geo::square(std::max(
                          geo::Real(0), pads[a].corner + pads[b].corner - 2)) &&
          !inside_drill(pads[a], bv, pads[b].corner) &&
          !inside_drill(pads[b], av, pads[a].corner))
        join(a, b);
    }
  }
  {
    std::vector<uint32_t> seen(nc);
    for (uint32_t i = 0; i < nc; ++i) {
      const auto &c = state.copper[i];
      const auto halo = (c.width_nm + 1) / 2 + 2;
      Bounds area{std::min(c.x1, c.x2) - halo, std::min(c.y1, c.y2) - halo,
                  std::max(c.x1, c.x2) + halo, std::max(c.y1, c.y2) + halo};
      size_t count = 0;
      if (no_cache) {
        count = np;
        std::iota(hits.begin(), hits.end(), 0);
      } else
        count = candidate.query(area, c.layers, hits.data());
      for (size_t j = 0; j < count; ++j) {
        auto p = hits[j];
        const auto &pad = pads[p];
        if (pad.net != c.net || !(pad.layers & c.layers) || pad.nonplated)
          continue;
        if (!check())
          goto done;
        if (copper_pad_contact(candidate, p, c))
          join(p, np + i);
      }
      bool ok = true;
      auto inspect = [&](uint32_t j) {
        if (j >= i || seen[j] == i + 1 || !ok)
          return;
        seen[j] = i + 1;
        const auto &other = state.copper[j];
        if (other.net != c.net || !(other.layers & c.layers))
          return;
        if (!check()) {
          ok = false;
          return;
        }
        if (copper_contact(c, other))
          join(np + i, np + j);
      };
      if (no_cache) {
        for (uint32_t j = 0; j < i && ok; ++j)
          inspect(j);
      } else
        state.index.cells(area, c.layers, [&](size_t cell) {
          auto &page = state.index.pages[cell / 64];
          if (page && page->cells[cell % 64])
            for (auto j : *page->cells[cell % 64])
              inspect(j);
        });
      if (!ok)
        goto done;
    }
  }
  for (uint32_t n = 0; n < d->nets()->size(); ++n) {
    std::map<uint32_t, std::vector<uint32_t>> groups;
    for (auto i = candidate.db->net_offsets[n];
         i < candidate.db->net_offsets[n + 1]; ++i) {
      auto pad = candidate.db->net_pads[i];
      groups[root(pad)].push_back(pad);
    }
    uint32_t largest = 0, total = 0;
    for (auto &[id, pins] : groups) {
      (void)id;
      largest = std::max(largest, static_cast<uint32_t>(pins.size()));
      total += static_cast<uint32_t>(pins.size());
      result->groups.push_back({n, std::move(pins)});
    }
    result->unresolved_pads += total - largest;
    if (!groups.empty())
      result->unresolved_groups += static_cast<uint32_t>(groups.size() - 1);
  }
  result->verified = true;
  result->components.resize(parent.size());
  for (uint32_t i = 0; i < parent.size(); ++i)
    result->components[i] = root(i);
  result->reason = "copper-and-pad-contact-graph";
done:
  result->seconds =
      std::chrono::duration<double>(std::chrono::steady_clock::now() - started)
          .count();
  return result;
}
using CopperKey = std::tuple<int64_t, int64_t, int64_t, int64_t, int64_t,
                             int64_t, int32_t, uint32_t>;
CopperKey copper_key(pcbdc_copper c) {
  if (std::tie(c.x1, c.y1) > std::tie(c.x2, c.y2)) {
    std::swap(c.x1, c.x2);
    std::swap(c.y1, c.y2);
  }
  return {c.x1, c.y1, c.x2, c.y2, c.width_nm, c.drill_nm, c.net, c.layers};
}
std::string repair_contract_digest(const RepairContract &c) {
  Hash hash;
  for (auto text : {c.source_physical_digest, c.board_sha256, c.pose_digest})
    hash.add(text.data(), text.size());
  hash.integer(c.groups.size());
  for (const auto &group : c.groups) {
    hash.integer(group.size());
    for (auto pad : group)
      hash.integer(pad);
  }
  hash.integer(c.plane_copper.size());
  for (auto c : c.plane_copper) {
    hash.integer(c.x1);
    hash.integer(c.y1);
    hash.integer(c.x2);
    hash.integer(c.y2);
    hash.integer(c.width_nm);
    hash.integer(c.drill_nm);
    hash.integer(c.net);
    hash.integer(c.layers);
  }
  return hash.finish();
}
std::vector<uint8_t> declared_plane_nets(const Database &db) {
  std::vector<uint8_t> result(db.design->nets()->size());
  if (auto planes = db.design->planes())
    for (auto p : *planes)
      result[p->net()] = 1;
  return result;
}
// Nets with a trunk pour (Plane.trunk): a pour over part of the board that serves as the root
// of the net's track tree. That the fill really connects is verified by KiCad, as for any
// plane net; the audit here never assumes it.
std::vector<uint8_t> trunk_plane_nets(const Database &db) {
  std::vector<uint8_t> result(db.design->nets()->size());
  if (auto planes = db.design->planes())
    for (auto p : *planes)
      if (p->trunk())
        result[p->net()] = 1;
  return result;
}
// Inside the plane outline and outside its holes, at least margin from every
// boundary. Geometry only: foreign copper may still cut the fill there.
bool plane_interior(const ir::Plane *plane, geo::Point at, geo::Real margin) {
  auto clear = [&](const std::vector<geo::Point> &loop) {
    for (size_t e = 0; e < loop.size(); ++e)
      if (geo::point_segment(at, loop[e], loop[(e + 1) % loop.size()]) <
          margin * margin)
        return false;
    return true;
  };
  auto outer = geo::loop(plane->outline());
  if (!geo::polygon_inside(at, outer) || (margin > 0 && !clear(outer)))
    return false;
  for (auto h : *plane->holes()) {
    auto hole = geo::loop(h);
    if (geo::polygon_inside(at, hole) || (margin > 0 && !clear(hole)))
      return false;
  }
  return true;
}
// ---- Part 3: repair contract ----
// The contract lists pad groups that an external check found connected. validate checks that it
// belongs to this candidate; preserved checks that new routing still joins every group.
void validate_repair_contract(const Candidate &c,
                              const RepairContract &contract) {
  auto valid_digest = [](const std::string &v) {
    return v.size() == 64 &&
           v.find_first_not_of("0123456789abcdef") == std::string::npos;
  };
  require(valid_digest(contract.source_physical_digest) &&
              valid_digest(contract.board_sha256) &&
              contract.pose_digest == c.pose_digest(),
          "Invalid/stale checked repair contract identity");
  std::vector<uint8_t> seen(c.db->design->pads()->size());
  for (const auto &group : contract.groups) {
    require(!group.empty(), "Empty checked terminal group");
    int32_t net = -1;
    for (auto pad : group) {
      require(pad < seen.size() && !seen[pad],
              "Duplicate/invalid checked terminal");
      seen[pad] = 1;
      auto n = c.db->design->pads()->Get(pad)->net();
      require(n >= 0 && (net < 0 || n == net),
              "Mixed-net checked terminal group");
      net = n;
    }
  }
  for (uint32_t pad = 0; pad < seen.size(); ++pad)
    require(bool(seen[pad]) == (c.db->design->pads()->Get(pad)->net() >= 0),
            "Incomplete checked terminal coverage");
  auto planes = declared_plane_nets(*c.db);
  for (auto metal : contract.plane_copper)
    require(metal.net >= 0 && uint32_t(metal.net) < planes.size() &&
                planes[uint32_t(metal.net)],
            "Non-plane copper in plane-anchor contract");
  require(contract.digest == repair_contract_digest(contract),
          "Checked repair contract digest mismatch");
}
bool repair_contract_preserved(const Candidate &c,
                               const RepairContract &contract,
                               const RouteState &state,
                               const Connectivity &graph) {
  if (!graph.verified)
    return false;
  auto planes = declared_plane_nets(*c.db);
  auto trunks = trunk_plane_nets(*c.db);
  std::vector<uint8_t> explicit_net(planes.size(), 1);
  for (const auto &group : contract.groups)
    for (auto pad : group)
      if (graph.components[pad] != graph.components[group.front()])
        explicit_net[uint32_t(c.db->design->pads()->Get(pad)->net())] = 0;
  for (uint32_t n = 0; n < planes.size(); ++n)
    // A trunk-pour net's checked groups may join through its fill; like other
    // plane nets it keeps its plane anchors below instead.
    if ((!planes[n] || (c.db->design->nets()->Get(n)->require_explicit_copper() && !trunks[n])) && !explicit_net[n])
      return false;
  std::set<CopperKey> remaining;
  for (auto metal : state.copper)
    remaining.insert(copper_key(metal));
  // A group joined only through a filled plane has no copper path the audit can see. Unless
  // the new routing joins that group with tracks, every plane anchor of the contract must
  // survive. Whether added foreign copper cuts the fill still needs an external check.
  for (auto metal : contract.plane_copper)
    if (!explicit_net[uint32_t(metal.net)] &&
        !remaining.contains(copper_key(metal)))
      return false;
  return true;
}
flatbuffers::Offset<ir::RepairContract>
save_repair_contract(flatbuffers::FlatBufferBuilder &b, const Candidate &c) {
  if (!c.repair_contract)
    return {};
  const auto &contract = *c.repair_contract;
  validate_repair_contract(c, contract);
  std::vector<flatbuffers::Offset<ir::CheckedGroup>> groups;
  for (const auto &group : contract.groups)
    groups.push_back(ir::CreateCheckedGroup(b, b.CreateVector(group)));
  std::vector<flatbuffers::Offset<ir::Copper>> copper;
  for (auto c : contract.plane_copper) {
    ir::Point a(c.x1, c.y1), z(c.x2, c.y2);
    copper.push_back(
        ir::CreateCopper(b, &a, &z, c.width_nm, c.drill_nm, c.net, c.layers));
  }
  return ir::CreateRepairContract(
      b, 1, b.CreateString(contract.source_physical_digest),
      b.CreateString(contract.board_sha256),
      b.CreateString(contract.pose_digest), b.CreateVector(groups),
      b.CreateVector(copper), b.CreateString(contract.digest));
}
void restore_repair_contract(Candidate &c, const ir::RepairContract *input) {
  if (!input)
    return;
  require(input->version() == 1, "Unsupported checked repair contract version");
  auto contract = std::make_shared<RepairContract>();
  contract->source_physical_digest = input->source_physical_digest()->str();
  contract->board_sha256 = input->board_sha256()->str();
  contract->pose_digest = input->pose_digest()->str();
  contract->digest = input->digest()->str();
  for (auto group : *input->groups())
    contract->groups.emplace_back(group->pads()->begin(), group->pads()->end());
  for (auto metal : *input->plane_copper()) {
    require(metal->a() && metal->b(), "Invalid plane anchor geometry");
    contract->plane_copper.push_back(
        {metal->a()->x(), metal->a()->y(), metal->b()->x(), metal->b()->y(),
         metal->width_nm(), metal->drill_nm(), metal->net(), metal->layers()});
  }
  validate_repair_contract(c, *contract);
  c.repair_contract = contract;
}

// ---- Part 4: digests and persistence ----
// JSON of the audit; hashes that identify a routing state (routing_hash, physical_routing_hash,
// routing_state_digest); the read-only accessors declared in engine.hpp; save_routing and
// restore_routing, which also decides whether saved copper may be trusted as it is.
std::string connectivity_json(const Connectivity &c) {
  std::ostringstream out;
  out << "{\"verified\":" << (c.verified ? "true" : "false")
      << ",\"scope\":\"explicit-copper-and-pads; "
         "reference-plane-fill-not-assumed\",\"reason\":\""
      << c.reason << "\",\"unresolved_pads\":"
      << (c.verified ? int64_t(c.unresolved_pads) : -1)
      << ",\"unresolved_terminal_groups\":"
      << (c.verified ? int64_t(c.unresolved_groups) : -1)
      << ",\"contact_pairs\":" << c.pairs << ",\"seconds\":" << c.seconds
      << ",\"groups\":[";
  for (size_t i = 0; i < c.groups.size(); ++i) {
    if (i)
      out << ',';
    out << "{\"net\":" << c.groups[i].first << ",\"pads\":[";
    for (size_t j = 0; j < c.groups[i].second.size(); ++j) {
      if (j)
        out << ',';
      out << c.groups[i].second[j];
    }
    out << "]}";
  }
  out << "]}";
  return out.str();
}
void routing_hash(Hash &hash, const std::shared_ptr<const RouteState> &state) {
  if (!state)
    return;
  for (const auto &c : state->copper) {
    for (auto v : {c.x1, c.y1, c.x2, c.y2, c.width_nm, c.drill_nm})
      hash.integer(static_cast<uint64_t>(v));
    hash.integer(static_cast<uint32_t>(c.net), 4);
    hash.integer(c.layers, 4);
  }
}
void physical_routing_hash(Hash &hash,
                           const std::shared_ptr<const RouteState> &state) {
  if (!state)
    return;
  auto canonical = state->copper;
  for (auto &c : canonical)
    if (std::tie(c.x2, c.y2) < std::tie(c.x1, c.y1)) {
      std::swap(c.x1, c.x2);
      std::swap(c.y1, c.y2);
    }
  auto key = [](const pcbdc_copper &c) {
    return std::tuple{c.net, c.layers, c.drill_nm, c.width_nm,
                      c.x1,  c.y1,     c.x2,       c.y2};
  };
  std::sort(canonical.begin(), canonical.end(),
            [&](const auto &a, const auto &b) { return key(a) < key(b); });
  canonical.erase(std::unique(canonical.begin(), canonical.end(),
                              [&](const auto &a, const auto &b) {
                                return key(a) == key(b);
                              }),
                  canonical.end());
  for (const auto &c : canonical) {
    for (auto value : {c.x1, c.y1, c.x2, c.y2, c.width_nm, c.drill_nm})
      hash.integer(static_cast<uint64_t>(value));
    hash.integer(static_cast<uint32_t>(c.net), 4);
    hash.integer(c.layers, 4);
  }
}
bool has_routing_geometry(const std::shared_ptr<const RouteState> &state) {
  return state && !state->copper.empty();
}
const std::vector<pcbdc_copper> &routing_copper(const Candidate &c) {
  static const std::vector<pcbdc_copper> empty;
  return c.routing ? c.routing->copper : empty;
}
bool routing_current(const Candidate &c) {
  return has_routing_geometry(c.routing) && c.routing->pose_digest == c.pose_digest();
}
bool routing_plane_access(const Candidate &c, uint32_t pad) {
  return c.routing && pad < c.routing->plane_access.size() && c.routing->plane_access[pad];
}
std::vector<uint32_t> routing_invalidated_nets(const Candidate &c) {
  return c.routing ? c.routing->invalidated_nets : std::vector<uint32_t>{};
}
const std::vector<uint32_t> *routing_components(const Candidate &c) {
  if (!c.routing || !c.routing->connectivity || !c.routing->connectivity->verified)
    return nullptr;
  return &c.routing->connectivity->components;
}
std::string routing_state_digest(const std::shared_ptr<const RouteState> &state,
                                 bool legacy = false,
                                 bool include_plane_access = true) {
  Hash hash;
  hash.add(state->evaluator_key.data(), state->evaluator_key.size());
  hash.add(state->pose_digest.data(), state->pose_digest.size());
  hash.integer(state->flags, 4);
  hash.add(state->evaluation_key.data(), state->evaluation_key.size());
  routing_hash(hash, state);
  for (auto value : state->connected)
    hash.integer(value, 1);
  for (auto value : state->attempted)
    hash.integer(value, 1);
  for (auto root : state->roots)
    hash.integer(root, 4);
  const auto &p = state->policy;
  for (auto v :
       {p.expansion_budget, p.predicate_budget,
        std::bit_cast<uint64_t>(p.seconds), static_cast<uint64_t>(p.grid_nm),
        p.seed, static_cast<uint64_t>(p.via_cost_nm), state->expansions,
        state->predicates, state->patterns, state->searches, state->inherited,
        std::bit_cast<uint64_t>(state->elapsed_s)})
    hash.integer(v);
  for (const auto *text : {&state->termination, &state->reuse_reason,
                           &state->guide_key, &state->detail_report}) {
    if (legacy && (text == &state->guide_key || text == &state->detail_report))
      continue;
    hash.integer(text->size());
    hash.add(text->data(), text->size());
  }
  for (auto value :
       {state->invalidated, uint64_t(state->dirty_regions), state->pad_tests,
        state->copper_tests, state->workspace_bytes,
        uint64_t(state->workspace_reused), state->access_choices,
        state->access_search_nodes, state->access_losses,
        uint64_t(state->access_groups), uint64_t(state->access_groups_complete),
        uint64_t(state->access_deficits),
        std::bit_cast<uint64_t>(state->access_s),
        uint64_t(state->invalidated_nets.size())})
    hash.integer(value);
  for (auto net : state->invalidated_nets)
    hash.integer(net, 4);
  if (include_plane_access)
    for (auto value : state->plane_access)
      hash.integer(value, 1);
  return hash.finish();
}
RoutingTables save_routing(flatbuffers::FlatBufferBuilder &builder,
                           const Candidate &candidate) {
  if (!candidate.routing)
    return {};
  require(candidate.routing->pose_digest == candidate.pose_digest(),
          "Reevaluate changed placement before saving routed state");
  require(candidate.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT,
          "Reevaluate stale evaluator before saving routed state");
  std::vector<flatbuffers::Offset<ir::Copper>> copper;
  std::vector<uint32_t> connected, attempted, plane_access;
  for (const auto &c : candidate.routing->copper) {
    const ir::Point a(c.x1, c.y1), b(c.x2, c.y2);
    copper.push_back(ir::CreateCopper(builder, &a, &b, c.width_nm, c.drill_nm,
                                      c.net, c.layers));
  }
  for (uint32_t i = 0; i < candidate.routing->connected.size(); ++i)
    if (candidate.routing->connected[i])
      connected.push_back(i);
  for (uint32_t i = 0; i < candidate.routing->attempted.size(); ++i)
    if (candidate.routing->attempted[i])
      attempted.push_back(i);
  const auto &s = *candidate.routing;
  for (uint32_t p = 0; p < s.plane_access.size(); ++p)
    if (s.plane_access[p])
      plane_access.push_back(p);
  auto termination = builder.CreateString(s.termination),
       reuse = builder.CreateString(s.reuse_reason);
  auto invalidated = builder.CreateVector(s.invalidated_nets);
  auto guide_key = builder.CreateString(s.guide_key),
       detail = builder.CreateString(s.detail_report);
  auto access_pads = builder.CreateVector(plane_access);
  ir::EvaluationMetaBuilder meta(builder);
  meta.add_termination(termination);
  meta.add_reuse_reason(reuse);
  meta.add_invalidated(s.invalidated);
  meta.add_dirty_regions(s.dirty_regions);
  meta.add_invalidated_nets(invalidated);
  meta.add_pad_tests(s.pad_tests);
  meta.add_copper_tests(s.copper_tests);
  meta.add_workspace_bytes(s.workspace_bytes);
  meta.add_workspace_reused(s.workspace_reused);
  meta.add_access_choices(s.access_choices);
  meta.add_access_search_nodes(s.access_search_nodes);
  meta.add_access_losses(s.access_losses);
  meta.add_access_groups(s.access_groups);
  meta.add_access_groups_complete(s.access_groups_complete);
  meta.add_access_deficits(s.access_deficits);
  meta.add_access_s(s.access_s);
  meta.add_guide_key(guide_key);
  meta.add_detail_report(detail);
  meta.add_plane_access_pads(access_pads);
  auto metadata = meta.Finish();
  return {builder.CreateVector(copper),
          builder.CreateVector(connected),
          builder.CreateVector(candidate.routing->roots),
          builder.CreateVector(attempted),
          builder.CreateString(candidate.routing->pose_digest),
          builder.CreateString(routing_state_digest(candidate.routing)),
          ir::RouteContext(
              candidate.routing->policy.expansion_budget,
              candidate.routing->policy.predicate_budget,
              candidate.routing->policy.seconds,
              candidate.routing->policy.grid_nm, candidate.routing->policy.seed,
              candidate.routing->policy.via_cost_nm,
              candidate.routing->expansions, candidate.routing->predicates,
              candidate.routing->patterns, candidate.routing->searches,
              candidate.routing->inherited, candidate.routing->elapsed_s),
          builder.CreateString(candidate.routing->evaluator_key),
          candidate.routing->flags,
          builder.CreateString(candidate.routing->evaluation_key),
          metadata};
}
void restore_routing(Candidate &candidate, const ir::CandidateState *source) {
  if (!source->copper())
    return;
  require((source->evaluation_version() == 2 ||
           source->evaluation_version() == 3 ||
           source->evaluation_version() == 4 ||
           source->evaluation_version() == 5 ||
           source->evaluation_version() == 6 ||
           source->evaluation_version() == 7) &&
              hex_digest(source->evaluation_key()),
          "Unsupported routed evaluation snapshot version; reevaluate with "
          "this engine");
  require(source->connected_pads() && source->roots() &&
              source->attempted_pads() && source->routing_state_digest() &&
              source->routing_pose_digest() && source->route_context() &&
              hex_digest(source->evaluator_key()),
          "Incomplete routed snapshot");
  auto state = std::make_shared<RouteState>(candidate);
  state->evaluator_key = source->evaluator_key()->str();
  state->flags = source->evaluation_flags();
  state->evaluation_key = source->evaluation_key()->str();
  require((state->flags &
           ~uint32_t(PCBDC_ROUTE_FRESH | PCBDC_ROUTE_NO_CACHE | PCBDC_ROUTE_GUIDED |
                     PCBDC_ROUTE_REPAIR | PCBDC_ROUTE_RETAINED_SEED |
                     PCBDC_ROUTE_PRIORITY_ONLY | PCBDC_ROUTE_BACKBONE_ONLY)) == 0,
          "Unknown snapshot evaluation flags");
  require(!(state->flags & PCBDC_ROUTE_RETAINED_SEED) ||
              source->evaluation_version() >= 5,
          "Retained-seed provenance requires snapshot version 5");
  const auto ctx = source->route_context();
  require(ctx->seconds() > 0 && std::isfinite(ctx->seconds()) &&
              ctx->seconds() <= 3600 && ctx->grid_nm() >= 25000 &&
              ctx->grid_nm() <= 1000000 && ctx->via_cost_nm() > 0 &&
              ctx->via_cost_nm() <= coordinate_limit &&
              ctx->expansion_budget() > 0 &&
              ctx->expansion_budget() <= 100000000 &&
              ctx->predicate_budget() > 0 &&
              ctx->predicate_budget() <= 1000000000 &&
              ctx->expansions() <= ctx->expansion_budget() &&
              ctx->predicates() <= ctx->predicate_budget() &&
              std::isfinite(ctx->elapsed_s()) && ctx->elapsed_s() >= 0,
          "Invalid routing context in snapshot");
  state->policy = {ctx->expansion_budget(),
                   ctx->predicate_budget(),
                   ctx->seconds(),
                   ctx->grid_nm(),
                   ctx->seed(),
                   ctx->via_cost_nm(), 0, 0, 0, 0, 0, 0};
  state->expansions = ctx->expansions();
  state->predicates = ctx->predicates();
  state->patterns = ctx->patterns();
  state->searches = ctx->searches();
  state->inherited = ctx->inherited();
  state->elapsed_s = ctx->elapsed_s();
  const auto meta = source->evaluation_meta();
  require(meta && meta->termination()->size() <= 256 &&
              meta->reuse_reason()->size() <= 256 &&
              meta->invalidated_nets()->size() <= state->roots.size() &&
              meta->dirty_regions() <=
                  candidate.db->design->components()->size() &&
              std::isfinite(meta->access_s()) && meta->access_s() >= 0 &&
              meta->access_s() <= state->elapsed_s + 1e-6,
          "Invalid evaluation metadata");
  state->termination = meta->termination()->str();
  state->reuse_reason = meta->reuse_reason()->str();
  state->invalidated = meta->invalidated();
  state->dirty_regions = meta->dirty_regions();
  for (auto net : *meta->invalidated_nets()) {
    require(net < state->roots.size() && (state->invalidated_nets.empty() ||
                                          net > state->invalidated_nets.back()),
            "Invalid invalidated-net metadata");
    state->invalidated_nets.push_back(net);
  }
  state->pad_tests = meta->pad_tests();
  state->copper_tests = meta->copper_tests();
  state->workspace_bytes = meta->workspace_bytes();
  state->workspace_reused = meta->workspace_reused();
  state->access_choices = meta->access_choices();
  state->access_search_nodes = meta->access_search_nodes();
  state->access_losses = meta->access_losses();
  state->access_groups = meta->access_groups();
  state->access_groups_complete = meta->access_groups_complete();
  state->access_deficits = meta->access_deficits();
  state->access_s = meta->access_s();
  state->guide_key = meta->guide_key() ? meta->guide_key()->str() : "";
  state->detail_report =
      meta->detail_report() ? meta->detail_report()->str() : "{}";
  if (source->evaluation_version() >= 4) {
    require(meta->plane_access_pads() &&
                meta->plane_access_pads()->size() <= state->plane_access.size(),
            "Missing/oversized plane-access snapshot witnesses");
    const bool legacy_checked_origin =
        source->evaluation_version() == 4 &&
        state->evaluator_key != PCBDC_BUILD_FINGERPRINT &&
        state->reuse_reason == "checked-seed-revalidated" &&
        state->termination == "checked-seed-revalidated";
    const bool checked_origin = source->evaluation_version() >= 5 &&
                                (state->flags & PCBDC_ROUTE_RETAINED_SEED);
    uint32_t previous = none;
    for (auto p : *meta->plane_access_pads()) {
      require(p < state->plane_access.size() &&
                  (previous == none || p > previous) &&
                  ((state->flags & PCBDC_ROUTE_GUIDED) || checked_origin ||
                   legacy_checked_origin),
              "Invalid plane-access snapshot witness");
      const auto net = candidate.db->design->pads()->Get(p)->net();
      bool declared = false;
      if (candidate.db->design->planes())
        for (auto plane : *candidate.db->design->planes())
          declared |= int32_t(plane->net()) == net;
      require(net >= 0 && declared,
              "Plane access refers to an undeclared reference net");
      state->plane_access[p] = 1;
      previous = p;
    }
  }
  require(state->detail_report.size() < 4'000'000,
          "Detailed diagnostics exceed snapshot limit");
  require(state->pose_digest == source->routing_pose_digest()->str(),
          "Routing placement digest mismatch");
  require(source->roots()->size() == state->roots.size() &&
              source->copper()->size() <= 1'000'000,
          "Routing snapshot size mismatch");
  const auto d = candidate.db->design;
  const auto full = d->layers()->size() == 32
                        ? UINT32_MAX
                        : (uint32_t(1) << d->layers()->size()) - 1;
  for (auto p : *source->connected_pads()) {
    require(p < state->connected.size() && d->pads()->Get(p)->net() >= 0,
            "Invalid connected pad in snapshot");
    state->connected[p] = 1;
  }
  for (auto p : *source->attempted_pads()) {
    require(p < state->attempted.size() && d->pads()->Get(p)->net() >= 0,
            "Invalid attempted pad in snapshot");
    state->attempted[p] = 1;
  }
  for (uint32_t i = 0; i < state->roots.size(); ++i) {
    auto p = source->roots()->Get(i);
    require(p == none || (p < state->connected.size() &&
                          d->pads()->Get(p)->net() == static_cast<int32_t>(i) &&
                          state->connected[p]),
            "Invalid routing root");
    state->roots[i] = p;
  }
  for (auto item : *source->copper()) {
    require(item->a() && item->b(), "Missing saved copper coordinates");
    for (auto v : {item->a()->x(), item->a()->y(), item->b()->x(),
                   item->b()->y(), item->width_nm(), item->drill_nm()})
      coordinate(v);
    require(item->net() >= 0 &&
                item->net() < static_cast<int32_t>(d->nets()->size()) &&
                item->width_nm() >= d->rules()->track_width_nm() &&
                item->drill_nm() >= 0 && item->layers() &&
                !(item->layers() & ~full),
            "Invalid saved copper");
    pcbdc_copper c{item->a()->x(), item->a()->y(),   item->b()->x(),
                item->b()->y(), item->width_nm(), item->drill_nm(),
                item->net(),    item->layers()};
    state->index.insert(c, static_cast<uint32_t>(state->copper.size()));
    state->copper.push_back(c);
  }
  require(routing_state_digest(state,
                               source->evaluation_version() == 2 &&
                                   !meta->detail_report(),
                               source->evaluation_version() >= 4) ==
              source->routing_state_digest()->str(),
          "Routing witness/coverage digest mismatch");
  state->connectivity = audit_connectivity(
      candidate, *state, (state->flags & PCBDC_ROUTE_NO_CACHE) != 0);
  candidate.routing = state;
}

// ---- Part 5: search workspace ----
// Stop is thrown when a budget runs out. Workspace holds the labels and the heap of the maze
// search: one per thread, reused between searches, with generation stamps instead of clearing.
struct Stop : std::exception {};
struct NodeKey {
  int32_t x, y;
  uint32_t layer;
  bool operator==(const NodeKey &) const = default;
};
struct SearchLabel {
  NodeKey key;
  double cost;
  uint32_t parent;
  uint32_t access = none;
};
struct HeapItem {
  double estimate, cost;
  uint32_t label;
};
struct Workspace {
  struct Slot {
    NodeKey key{};
    uint32_t generation = 0, label = 0;
  };
  std::vector<Slot> slots;
  std::vector<SearchLabel> labels;
  std::vector<HeapItem> heap;
  uint32_t generation = 0;
  size_t label_limit = 0;
  // Option MAZE_LABELS raises the label cap per search (default 250 000). A search without global guides for a
  // long net that must find its way around earlier copper can fill the default even on an otherwise empty board.
  static size_t label_cap() {   // read per search: the Python flow sets it for one stage only
    const char *v = pcbdc::option("MAZE_LABELS");
    return v && *v ? std::clamp<size_t>(size_t(std::atoll(v)), 250'000, 8'000'000) : size_t(250'000);
  }
  void prepare(size_t maximum) {
    label_limit = std::min<size_t>(label_cap(), std::max<size_t>(1024, maximum));
    size_t capacity = 1;
    while (capacity < label_limit * 2)
      capacity *= 2;
    if (slots.size() < capacity) {
      slots.assign(capacity, {});
      generation = 0;
    }
    if (++generation == 0) {
      for (auto &s : slots)
        s.generation = 0;
      ++generation;
    }
    labels.clear();
    heap.clear();
    labels.reserve(label_limit);
    heap.reserve(label_limit * 2);
  }
  static uint64_t hash(NodeKey k) {
    uint64_t v = (uint64_t(static_cast<uint32_t>(k.x)) << 32) |
                 static_cast<uint32_t>(k.y);
    v ^= uint64_t(k.layer) * 0x9e3779b97f4a7c15ULL;
    v ^= v >> 30;
    v *= 0xbf58476d1ce4e5b9ULL;
    v ^= v >> 27;
    v *= 0x94d049bb133111ebULL;
    return v ^ (v >> 31);
  }
  uint32_t label(NodeKey key, double cost, uint32_t parent) {
    size_t i = hash(key) & (slots.size() - 1);
    while (slots[i].generation == generation && !(slots[i].key == key))
      i = (i + 1) & (slots.size() - 1);
    auto &s = slots[i];
    if (s.generation != generation) {
      if (labels.size() >= label_limit)
        throw Stop();
      s = {key, generation, static_cast<uint32_t>(labels.size())};
      labels.push_back({key, cost, parent});
      return s.label;
    }
    if (cost + 1e-6 >= labels[s.label].cost)
      return none;
    labels[s.label].cost = cost;
    labels[s.label].parent = parent;
    return s.label;
  }
  static bool less(const HeapItem &a, const HeapItem &b) {
    if (a.estimate != b.estimate)
      return a.estimate > b.estimate;
    if (a.cost != b.cost)
      return a.cost > b.cost;
    return a.label > b.label;
  }
  void push(uint32_t label, double h) {
    if (heap.size() >= label_limit * 4)
      throw Stop();
    heap.push_back({labels[label].cost + h, labels[label].cost, label});
    std::push_heap(heap.begin(), heap.end(), less);
  }
  HeapItem pop() {
    std::pop_heap(heap.begin(), heap.end(), less);
    auto result = heap.back();
    heap.pop_back();
    return result;
  }
};
thread_local Workspace workspace;
using Goal = RoutePoint;
// One way out of a pad: a short path (escape track, or track and via) and its cost.
struct AccessChoice {
  std::vector<Goal> path;
  double cost = 0;
};
// ---- Part 6: Evaluator ----
// The router. One Evaluator serves one call: it takes a candidate, builds a new RouteState
// (starting from the candidate's copper where that may be reused) and returns it from run().
// The same struct, with its clearance test, is used by package access, cleanup, polish, local
// repair and the planners' geometry tests, which construct an Evaluator and call its parts.
//
// Sections, in order, with the first function of each:
//   State and constructor ............ reject, Evaluator(...)
//   Budget and clearance checks ...... budget, board_clear, clear
//   Width and current rules .......... hard_floor (through segment_width)
//   Laying copper .................... trace, via, add
//   Goals ............................ goals, trunk_landings, trunk_goals
//   Package access ................... choice_clear, pending, joint_access
//   Pattern and maze search .......... commit, patterns, maze, failure
//   Guided realization ............... guided_patterns, guided_pad
//   Planes ........................... realize_planes
//   Reporting ........................ detail_report
//   Coupled repair ................... repair_net_cap, regional_candidates, coupled_repair;
//                                      then finish and run_links
//   Allocations ...................... commit_trunk, commit_allocation, realize_allocations
//   run
struct Evaluator {
  // ---- State and constructor ----
  // `geometry` is a private copy of the candidate; `state` is the RouteState being built.
  // The constructor validates the options, collects outline, holes and keep-outs, decides how
  // much of the candidate's existing copper to start from (all of it, only nets untouched by
  // moved parts, or none) and computes the evaluation key.
  Candidate geometry;
  const Candidate &candidate;
  std::set<CopperKey> access_owned;
  pcbdc_route_options options;
  uint32_t flags;
  const pcbdc_cancel *cancel;
  std::shared_ptr<RouteState> state;
  std::chrono::steady_clock::time_point start, deadline;
  std::vector<uint32_t> pad_hits, seen;
  std::vector<uint8_t>
      copper_enabled; // Oracle overlay tombstones; empty in routing.
  uint32_t seen_generation = 0;
  std::vector<geo::Point> outline;
  std::vector<std::vector<geo::Point>> holes;
  struct Keepout {
    std::vector<geo::Point> polygon;
    uint32_t layers;
    uint32_t source;
    std::vector<uint32_t> nets; // empty: no copper at all
  };
  std::vector<Keepout> keepouts;
  uint32_t full_layers, signal_layers = 0;
  int64_t max_clearance = 0;
  std::vector<std::vector<AccessChoice>> accesses;
  bool access_ready = false, planning_access = false;
  int64_t access_halo = 0;
  bool guided = false, repair_active = false;
  std::vector<std::vector<Guide>> net_guides;
  std::vector<uint8_t> plane_nets, tapped, trunk_nets;
  std::vector<uint32_t> blockers;
  std::shared_ptr<Connectivity> goal_graph;
  uint64_t allocations_realized = 0, allocations_failed = 0,
           allocations_reused = 0;
  // Planned tasks refused in realize_allocations because they run on a branch-only layer without being a leaf
  // load branch. The global planner does not produce such tasks; this counts any that arrive anyway.
  uint64_t branch_only_refusals = 0;
  uint64_t guide_patterns = 0, guide_searches = 0, guide_widenings = 0,
           refined_searches = 0, corridor_failures = 0, access_failures = 0,
           tap_failures = 0, realized_taps = 0, repair_trials = 0,
           repair_commits = 0, checked_contract_rejections = 0,
           repair_duplicate_skips = 0;
  std::vector<std::string> detail_failures, repair_transactions, allocation_rejections;
  std::set<std::pair<std::string, std::vector<uint32_t>>> repair_attempted;
  std::vector<std::pair<uint32_t, std::vector<uint32_t>>> conflict_sets;
  double guide_patterns_s = 0, maze_s = 0, plane_s = 0, repair_s = 0;
  const char *maze_outcome = "not-started";
  std::string access_context;
  bool explain_rejection = false;
  const char *rejection_kind = nullptr;
  uint32_t rejection_object = none;
  bool reject(const char *kind, uint32_t object = none) {
    if (explain_rejection) {
      rejection_kind = kind;
      rejection_object = object;
    }
    return false;
  }
  struct Measure {
    double &seconds;
    std::chrono::steady_clock::time_point start =
        std::chrono::steady_clock::now();
    ~Measure() {
      seconds += std::chrono::duration<double>(
                     std::chrono::steady_clock::now() - start)
                     .count();
    }
  };
  explicit Evaluator(const Candidate &c, pcbdc_route_options o, uint32_t f = 0,
                     const pcbdc_cancel *token = nullptr)
      : geometry(c), candidate(geometry), options(o), flags(f), cancel(token),
        state(std::make_shared<RouteState>(c)),
        start(std::chrono::steady_clock::now()),
        pad_hits(c.db->design->pads()->size()) {
    require(o.seconds > 0 && std::isfinite(o.seconds) && o.seconds <= 3600 &&
                o.expansion_budget > 0 && o.expansion_budget <= 100'000'000 &&
                o.predicate_budget > 0 && o.predicate_budget <= 1'000'000'000 &&
                o.grid_nm >= 25'000 && o.grid_nm <= 1'000'000 &&
                o.via_cost_nm > 0 && o.via_cost_nm <= coordinate_limit &&
                o.repair_trials <= 10'000 && o.repair_nets <= 16 &&
                o.net_order <= PCBDC_NET_ORDER_SHORT &&
                o.repair_mode <= PCBDC_REPAIR_NEGOTIATED &&
                o.search_flags <= (PCBDC_SEARCH_PENDING_SLICE | PCBDC_SEARCH_WIDE_GOALS) &&
                o.reserved == 0,
            "Invalid routing budget/grid");
    deadline =
        start + std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                    std::chrono::duration<double>(o.seconds));
    state->policy = o;
    state->flags = flags;
    state->workspace_reused = !workspace.slots.empty();
    if (flags & PCBDC_ROUTE_NO_CACHE)
      for (auto &page : geometry.pages) {
        page = std::make_shared<Page>(*page);
        std::atomic_store(&page->spatial,
                          std::shared_ptr<const SpatialIndex>());
      }
    auto d = c.db->design;
    for (auto m : protected_access_copper(c))
      access_owned.insert(copper_key(m));
    guided = flags & PCBDC_ROUTE_GUIDED;
    plane_nets.resize(d->nets()->size());
    trunk_nets = trunk_plane_nets(*c.db);
    tapped.resize(d->pads()->size());
    blockers.resize(d->nets()->size());
    if (guided) {
      state->guide_key = global_identity(c);
      net_guides.resize(d->nets()->size());
      for (auto g : routing_guides(c))
        net_guides[g.net].push_back(g);
      for (auto t : plane_taps(c))
        if (!d->nets()->Get(t.net)->require_explicit_copper() || trunk_nets[t.net]) plane_nets[t.net] = 1;
      // A net with a trunk pour is complete through its track backbone and taps: a guided
      // pass never adds a second track tree for it, even when no tap remains to plan.
      for (uint32_t n = 0; n < trunk_nets.size(); ++n)
        if (trunk_nets[n]) plane_nets[n] = 1;
    }
    for (auto net : *d->nets())
      max_clearance = std::max(max_clearance, net->clearance_nm());
    full_layers = d->layers()->size() == 32
                      ? UINT32_MAX
                      : (uint32_t(1) << d->layers()->size()) - 1;
    for (uint32_t l = 0; l < d->layers()->size(); ++l)
      if (d->layers()->Get(l)->routing())
        signal_layers |= uint32_t(1) << l;
    outline = geo::loop(d->outline());
    for (auto p : *d->cutouts())
      holes.push_back(geo::loop(p));
    uint32_t exclusion_id = 0;
    for (auto ex : *d->exclusions()) {
      const bool chosen = ex->kind()->str() == "net-copper" && ex->nets();
      if (ex->kind()->str() == "copper" || ex->kind()->str() == "rf" || chosen) {
        const auto pose = ex->anchor() < 0
                              ? pcbdc_pose{}
                              : c.pose(static_cast<uint32_t>(ex->anchor()));
        keepouts.push_back(
            {geo::loop(ex->polygon(), ex->anchor() < 0 ? nullptr : &pose),
             ex->layer_mask(), exclusion_id,
             chosen ? std::vector<uint32_t>(ex->nets()->begin(), ex->nets()->end())
                    : std::vector<uint32_t>{}});
      }
      ++exclusion_id;
    }
    const bool matching_policy =
        c.routing && c.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT &&
        c.routing->policy.grid_nm == o.grid_nm &&
        c.routing->policy.via_cost_nm == o.via_cost_nm &&
        c.routing->policy.seed == o.seed &&
        c.routing->guide_key == state->guide_key;
    const auto retained_seed = guided ? global_retained_seed(c) : std::string{};
    const bool checked_contract = bool(c.repair_contract);
    if (checked_contract)
      state->flags |= PCBDC_ROUTE_RETAINED_SEED;
    if (checked_contract) {
      validate_repair_contract(c, *c.repair_contract);
      require(!(flags & PCBDC_ROUTE_FRESH),
              "Checked repair contract requires its retained copper seed");
      require(c.routing &&
                  c.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT &&
                  c.routing->pose_digest == c.pose_digest(),
              "Checked repair contract requires current copper");
    }
    const bool retained_plan = !retained_seed.empty();
    if (retained_plan) {
      require(!(flags & PCBDC_ROUTE_FRESH),
              "Incremental allocation requires its retained copper seed");
      require(c.routing &&
                  c.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT &&
                  c.routing->pose_digest == c.pose_digest() &&
                  (c.digest() == retained_seed ||
                   c.routing->guide_key == state->guide_key),
              "Incremental allocation has a missing or changed copper seed");
    }
    if (retained_plan || checked_contract ||
        (matching_policy && !(flags & (PCBDC_ROUTE_FRESH | PCBDC_ROUTE_NO_CACHE)) &&
         c.routing->pose_digest == state->pose_digest)) {
      state->copper = c.routing->copper;
      state->connected = c.routing->connected;
      state->attempted = c.routing->attempted;
      state->plane_access = c.routing->plane_access;
      state->roots = c.routing->roots;
      state->index = c.routing->index;
      state->inherited = state->copper.size();
      state->reuse_reason = checked_contract
                                ? "checked-contract-retained-copper"
                            : retained_plan ? "coordinated-plan-retained-copper"
                                            : "matching-placement-and-policy";
    } else if (matching_policy &&
               !(flags & (PCBDC_ROUTE_FRESH | PCBDC_ROUTE_NO_CACHE)) && c.dirty &&
               c.dirty->base_pose_digest == c.routing->pose_digest) {
      state->dirty_regions = static_cast<uint32_t>(c.dirty->regions.size());
      std::vector<uint8_t> affected(d->nets()->size());
      const auto r = d->rules();
      const auto halo = std::max({max_clearance, r->hole_clearance_nm(),
                                  r->pad_hole_clearance_nm(),
                                  r->same_net_pad_clearance_nm()}) +
                        2;
      for (const auto &region : c.dirty->regions) {
        auto component = d->components()->Get(region.component);
        for (uint32_t p = component->first_pad();
             p < component->first_pad() + component->pad_count(); ++p) {
          auto net = d->pads()->Get(p)->net();
          if (net >= 0)
            affected[static_cast<uint32_t>(net)] = 1;
        }
        for (const auto &copper : c.routing->copper) {
          const auto radius = (copper.width_nm + 1) / 2 + halo;
          Bounds swept{std::min(copper.x1, copper.x2) - radius,
                       std::min(copper.y1, copper.y2) - radius,
                       std::max(copper.x1, copper.x2) + radius,
                       std::max(copper.y1, copper.y2) + radius};
          if (swept.meets(region.before) || swept.meets(region.after))
            affected[static_cast<uint32_t>(copper.net)] = 1;
        }
      }
      for (uint32_t net = 0; net < affected.size(); ++net) {
        if (affected[net])
          state->invalidated_nets.push_back(net);
        else {
          state->roots[net] = c.routing->roots[net];
          for (auto p = c.db->net_offsets[net]; p < c.db->net_offsets[net + 1];
               ++p) {
            const auto pad = c.db->net_pads[p];
            state->connected[pad] = c.routing->connected[pad];
            state->attempted[pad] = c.routing->attempted[pad];
            state->plane_access[pad] = c.routing->plane_access[pad];
          }
        }
      }
      for (const auto &copper : c.routing->copper)
        if (!affected[static_cast<uint32_t>(copper.net)]) {
          state->index.insert(copper,
                              static_cast<uint32_t>(state->copper.size()));
          state->copper.push_back(copper);
        }
      state->inherited = state->copper.size();
      state->invalidated = c.routing->copper.size() - state->inherited;
      state->reuse_reason = "local-region-and-net-invalidation";
    } else if (c.routing) {
      state->invalidated = c.routing->copper.size();
      state->reuse_reason =
          (flags & PCBDC_ROUTE_NO_CACHE) ? "cache-disabled"
          : (flags & PCBDC_ROUTE_FRESH)  ? "fresh-reference"
          : c.routing->evaluator_key != PCBDC_BUILD_FINGERPRINT
              ? "evaluator-changed"
          : c.routing->pose_digest != state->pose_digest
              ? "placement-changed"
              : "routing-policy-changed";
    }
    for (size_t p = 0; p < candidate.pages.size(); ++p)
      for (const auto &pad : candidate.spatial(p)->prepared)
        require(pad.supported, "Unsupported pad primitive or nonzero pad/drill "
                               "offset in routing request");
    tapped = state->plane_access;
    if (state->inherited || std::any_of(tapped.begin(), tapped.end(),
                                        [](auto value) { return value != 0; }))
      state->flags |= PCBDC_ROUTE_RETAINED_SEED;
    Hash key;
    key.add(PCBDC_BUILD_FINGERPRINT, std::strlen(PCBDC_BUILD_FINGERPRINT));
    key.add(state->pose_digest.data(), state->pose_digest.size());
    key.add(state->guide_key.data(), state->guide_key.size());
    if (c.repair_contract)
      key.add(c.repair_contract->digest.data(),
              c.repair_contract->digest.size());
    if(c.packages) {
      auto identity=package_routing_identity(c);
      key.add(identity.data(),identity.size());
    }
    if(c.access) {
      auto identity=access_identity(c);
      key.add(identity.data(),identity.size());
    }
    for (auto value : {o.expansion_budget, o.predicate_budget,
                       std::bit_cast<uint64_t>(o.seconds), uint64_t(o.grid_nm),
                       o.seed, uint64_t(o.via_cost_nm), uint64_t(state->flags)})
      key.integer(value);
    // The optional settings enter the key only when set, so the key of a default run does
    // not change when a new setting is added.
    if (o.repair_trials || o.repair_nets || o.net_order || o.repair_mode)
      for (uint64_t value : {uint64_t(o.repair_trials), uint64_t(o.repair_nets),
                             uint64_t(o.net_order), uint64_t(o.repair_mode)})
        key.integer(value);
    if (o.search_flags)
      key.integer(uint64_t(o.search_flags));
    if (state->inherited && c.routing) {
      auto input = routing_state_digest(c.routing);
      key.add(input.data(), input.size());
    }
    state->evaluation_key = key.finish();
  }
  // ---- Budget and clearance checks ----
  // budget() throws Stop when the call is cancelled or out of time, expansions or predicate
  // tests. board_clear() tests a segment against outline, cutouts and keep-outs. clear() is the
  // exact legality test for one track or via: board, then pads, then existing copper.
  void budget() {
    if (cancel && cancel->requested.load(std::memory_order_relaxed)) {
      state->termination = "cancelled";
      throw Stop();
    }
    if (state->predicates >= options.predicate_budget) {
      state->termination = "predicate-budget";
      throw Stop();
    }
    if (state->expansions >= options.expansion_budget) {
      state->termination = "expansion-budget";
      throw Stop();
    }
    if (std::chrono::steady_clock::now() >= deadline) {
      state->termination = "deadline";
      throw Stop();
    }
  }
  bool board_clear(pcbdc_point a, pcbdc_point b, geo::Real r, uint32_t layers) {
    auto aa = geo::point(a), bb = geo::point(b);
    const auto edge = r + candidate.db->design->rules()->edge_nm() + 2;
    if (!geo::polygon_inside(aa, outline) || !geo::polygon_inside(bb, outline))
      return reject("outline");
    for (size_t i = 0; i < outline.size(); ++i)
      if (geo::segment_distance(aa, bb, outline[i],
                                outline[(i + 1) % outline.size()]) <
          edge * edge)
        return reject("outline-edge", uint32_t(i));
    for (size_t i = 0; i < holes.size(); ++i)
      if (geo::polygon_distance(aa, bb, holes[i]) < edge * edge)
        return reject("cutout", uint32_t(i));
    for (const auto &keepout : keepouts)
      if (keepout.nets.empty() && (keepout.layers & layers) &&
          geo::polygon_distance(aa, bb, keepout.polygon) <
              geo::square(r + candidate.db->design->rules()->clearance_nm() +
                          2))
        return reject("exclusion", keepout.source);
    return true;
  }
  bool clear(pcbdc_point a, pcbdc_point b, uint32_t layers, int64_t width,
             int32_t net, int64_t drill = 0) {
    if (explain_rejection) {
      rejection_kind = nullptr;
      rejection_object = none;
    }
    if (state->predicates >= options.predicate_budget) {
      state->termination = "predicate-budget";
      throw Stop();
    }
    ++state->predicates;
    if (cancel && cancel->requested.load(std::memory_order_relaxed)) {
      state->termination = "cancelled";
      throw Stop();
    }
    if ((state->predicates & 63) == 0 &&
        std::chrono::steady_clock::now() >= deadline) {
      state->termination = "deadline";
      throw Stop();
    }
    const auto d = candidate.db->design;
    const auto clearance =
        d->nets()->Get(static_cast<uint32_t>(net))->clearance_nm();
    const geo::Real radius = geo::Real(width) / 2;
    if (!board_clear(a, b, radius, layers))
      return false;
    for (const auto &keepout : keepouts)
      if (!keepout.nets.empty() && (keepout.layers & layers) &&
          std::find(keepout.nets.begin(), keepout.nets.end(),
                    static_cast<uint32_t>(net)) != keepout.nets.end() &&
          geo::polygon_distance(geo::point(a), geo::point(b), keepout.polygon) <
              geo::square(radius + 2))
        return reject("exclusion", keepout.source);
    const auto halo = width / 2 +
                      std::max({max_clearance, d->rules()->hole_clearance_nm(),
                                d->rules()->pad_hole_clearance_nm(),
                                d->rules()->same_net_pad_clearance_nm()}) +
                      2;
    Bounds area{std::min(a.x, b.x) - halo, std::min(a.y, b.y) - halo,
                std::max(a.x, b.x) + halo, std::max(a.y, b.y) + halo};
    size_t count = 0;
    if (flags & PCBDC_ROUTE_NO_CACHE) {
      count = pad_hits.size();
      std::iota(pad_hits.begin(), pad_hits.end(), 0);
    } else
      count = candidate.query(area, layers, pad_hits.data());
    for (size_t i = 0; i < count; ++i) {
      const auto index = pad_hits[i];
      auto raw = d->pads()->Get(index);
      auto page = candidate.spatial(raw->component() / page_size);
      const auto &pad = page->prepared[index - page->first_pad];
      ++state->pad_tests;
      if ((pad.layers & layers) && (pad.net != net || (drill && pad.smd && !pad.via_in_pad))) {
        const auto gap =
            pad.net == net
                ? d->rules()->same_net_pad_clearance_nm()
                : std::max(clearance,
                           pad.net >= 0
                               ? d->nets()
                                     ->Get(static_cast<uint32_t>(pad.net))
                                     ->clearance_nm()
                               : d->rules()->clearance_nm());
        if (geo::pad_intersects(candidate, index, geo::point(a), geo::point(b),
                                radius, gap))
          return reject("pad", index);
      }
      if (pad.drill_radius > 0 && (drill || pad.nonplated || pad.net != net)) {
        auto local = [&](pcbdc_point p) {
          const auto x = p.x - pad.drill_x, y = p.y - pad.drill_y;
          return geo::Point{pad.cs * x - pad.sn * y, pad.sn * x + pad.cs * y};
        };
        const auto own_radius = drill ? geo::Real(drill) / 2 : radius;
        const auto gap = drill ? std::max(d->rules()->hole_clearance_nm(),
                                          d->rules()->pad_hole_clearance_nm())
                               : clearance;
        if (geo::segment_rectangle(local(a), local(b),
                                   pad.drill_hx - pad.drill_radius,
                                   pad.drill_hy - pad.drill_radius) <
            geo::square(pad.drill_radius + own_radius + gap + 2))
          return reject("pad-hole", index);
      }
    }
    if (seen.size() < state->copper.size())
      seen.resize(state->copper.size(), 0);
    if (++seen_generation == 0) {
      std::fill(seen.begin(), seen.end(), 0);
      ++seen_generation;
    }
    bool allowed = true;
    auto inspect = [&](uint32_t i) {
      if (!allowed || (!copper_enabled.empty() && !copper_enabled[i]) ||
          seen[i] == seen_generation)
        return;
      seen[i] = seen_generation;
      ++state->copper_tests;
      const auto &copper = state->copper[i];
      const pcbdc_copper proposed{a.x, a.y, b.x, b.y, width, drill, net, layers};
      if (copper_conflict(*candidate.db, proposed, copper)) {
        allowed = false;
        reject("copper", i);
        if ((guided || explain_rejection) && copper.net != net)
          ++blockers[static_cast<uint32_t>(copper.net)];
      }
    };
    if (flags & PCBDC_ROUTE_NO_CACHE) {
      for (uint32_t i = 0; i < state->copper.size() && allowed; ++i)
        inspect(i);
      return allowed;
    }
    state->index.cells(area, layers, [&](size_t cell) {
      if (!allowed)
        return;
      const auto &page = state->index.pages[cell / 64];
      if (!page || !page->cells[cell % 64])
        return;
      for (auto i : *page->cells[cell % 64]) {
        inspect(i);
      }
    });
    return allowed;
  }
  // ---- Width and current rules ----
  // Everything that decides how wide a segment of a net must be at a given place, and which
  // via it takes: preferred and hard widths, neck zones around pads, per-layer minimums, and
  // the per-branch current rules of power nets. segment_width() is the one result the rest
  // of the router uses.
  //
  // Passes that route power nets first lay each net at its preferred width before falling
  // back to its minimum; zero means the declared minimum width.
  std::vector<int64_t> width_override;
  // Hard power widths (option PLAN_POWER_WIDTHS=2): a net with a preferred width is routed at
  // that width by every pass (plan realization, maze, repair, link repair). Only the last
  // millimetre into a pad narrower than the trunk may narrow to the declared minimum (a neck).
  // A connection that does not fit stays open; the net is never laid thinner instead.
  bool hard_widths = [] {
    const char *v = pcbdc::option("PLAN_POWER_WIDTHS");
    return v && std::atoi(v) == 2;
  }();
  // Option HARD_WIDTH_NETS (comma-separated net names) limits the rule to those nets: a logic
  // supply rail with many pads and a preferred width is not a power trunk, and holding it to
  // that width leaves connections open.
  // option HARD_WIDTH_FLOOR_PCT (default 100): the hard floor as a share of the preferred width.
  // Below 100 the preferred width stays a planner/polish goal and only the floor is enforced.
  int64_t hard_floor_pct = [] {
    const char *v = pcbdc::option("HARD_WIDTH_FLOOR_PCT");
    return v ? std::clamp<int64_t>(std::atoll(v), 10, 100) : int64_t(100);
  }();
  int64_t hard_floor(uint32_t n) const {
    const auto net = candidate.db->design->nets()->Get(n);
    return std::max<int64_t>(net->width_nm(), net->preferred_width_nm() * hard_floor_pct / 100);
  }
  mutable std::vector<int8_t> hard_net;
  bool hard_trunk(uint32_t n) const {
    if (!hard_widths)
      return false;
    if (hard_net.empty()) {
      const auto nets = candidate.db->design->nets();
      const char *names = pcbdc::option("HARD_WIDTH_NETS");
      const std::string list = names ? "," + std::string(names) + "," : "";
      hard_net.assign(nets->size(), 0);
      for (uint32_t i = 0; i < nets->size(); ++i)
        hard_net[i] = nets->Get(i)->preferred_width_nm() > nets->Get(i)->width_nm() &&
                      (list.empty() || list.find("," + nets->Get(i)->name()->str() + ",") != std::string::npos);
    }
    return hard_net[n];
  }
  mutable std::vector<std::vector<std::array<double, 6>>> hard_necks; // per net: x, y, reach, neck width, copper layers, smaller pad side of each pad
  // Neck width allowed at p, or 0 outside every neck zone. Pads narrower than the trunk neck to the
  // declared minimum; pads as wide as the trunk (bulk capacitors, inductors, module pins packed at
  // courtyard contact) neck to half the trunk, never to the minimum.
  // With option NECK_PAD_LAYERS a neck zone exists only on the pad's own copper layers: under a surface-mount
  // pad the inner layers are ordinary trunk, so a track passing below a fine-pitch pin is not laid thin.
  // Without the option (the default) the zone applies on every layer, which leaves fewer connections open.
  bool neck_all_layers = pcbdc::option("NECK_PAD_LAYERS") == nullptr;
  int64_t hard_neck(pcbdc_point p, uint32_t n, uint32_t layers = ~uint32_t(0)) const {
    if (hard_necks.empty())
      hard_necks.resize(candidate.db->design->nets()->size());
    auto &list = hard_necks[n];
    if (list.empty()) {
      const double trunk = double(candidate.db->design->nets()->Get(n)->preferred_width_nm());
      for (auto j = candidate.db->net_offsets[n]; j < candidate.db->net_offsets[n + 1]; ++j) {
        const auto pad = candidate.db->net_pads[j];
        const auto size = candidate.db->design->pads()->Get(pad)->size();
        const bool wide = size && double(std::min(size->x(), size->y())) >= 0.8 * trunk;
        const double narrow = double(candidate.db->design->nets()->Get(n)->width_nm());
        const auto at = candidate.pad(pad);
        const auto fanout = candidate.db->design->components()->Get(uint32_t(candidate.db->design->pads()->Get(pad)->component()))->fanout();
        // The fat trace of a pair stands for two thin tracks: it may stay thin for 3.5 mm around a through-hole pad,
        // enough to thread a 2.54 mm pin field to an inner pin (0.74 mm between pads; the fat trace needs 0.76).
        // Option PAIR_TAIL_NM sets that length; the Python flow tries the ordinary 1 mm first (an outer-row pin needs no more).
        const char *tail_nm = pcbdc::option("PAIR_TAIL_NM");
        const double tail = pair_fat(candidate.db->design->nets()->Get(n)->name()->str()) &&
                                    std::popcount(uint32_t(candidate.db->design->pads()->Get(pad)->copper_layers())) > 1
                                ? (tail_nm && *tail_nm ? std::clamp(std::atof(tail_nm), 1'000'000.0, 6'000'000.0) : 3'500'000.0) : 1'000'000.0;
        list.push_back({double(at.x), double(at.y),
                        (size ? std::hypot(double(size->x()), double(size->y())) / 2 : 0) +
                            (fanout && !wide ? std::max(tail, double(fanout->rings()) * double(fanout->ring_pitch_nm()) + 1'000'000.0) : tail),
                        // A wide pad in a row (module or connector pins at 2.54 mm: 0.74 mm between 1.8 mm pads) cannot
                        // pass even a half-width track beside its neighbours; only two-terminal parts keep the half-width neck.
                        wide && candidate.db->design->components()->Get(uint32_t(candidate.db->design->pads()->Get(pad)->component()))->pad_count() <= 4
                            ? std::max(narrow, trunk / 2) : narrow,
                        double(candidate.db->design->pads()->Get(pad)->copper_layers()),
                        size ? double(std::min(size->x(), size->y())) : 0.0});
      }
      list.push_back({0, 0, -1, 0, 0, 0}); // sentinel: built
    }
    double best = 0;
    for (const auto &q : list)
      if (q[2] > 0 && ((uint32_t(q[4]) & layers) || neck_all_layers) && std::hypot(double(p.x) - q[0], double(p.y) - q[1]) <= q[2])
        best = best == 0 ? q[3] : std::min(best, q[3]);
    return int64_t(best);
  }
  int64_t net_width(int32_t net) const {
    const auto n = static_cast<uint32_t>(net);
    if (n < width_override.size() && width_override[n])
      return width_override[n];
    const auto row = candidate.db->design->nets()->Get(n);
    return hard_trunk(n) ? hard_floor(n) : row->width_nm();
  }
  // Adaptive neckdown (power skeleton): a connection that failed at preferred
  // width retries with only segments ending within neck_nm of one of the net's
  // pads at the declared minimum width; elsewhere it stays wide.
  int32_t neck_net = -1;
  int64_t neck_nm = 1'000'000;
  bool near_net_pad(pcbdc_point p, int32_t net) const {
    const auto n = static_cast<uint32_t>(net);
    for (auto j = candidate.db->net_offsets[n]; j < candidate.db->net_offsets[n + 1]; ++j) {
      const auto pad = candidate.db->net_pads[j];
      const auto at = candidate.pad(pad);
      const auto size = candidate.db->design->pads()->Get(pad)->size();
      const double reach = (size ? std::hypot(double(size->x()), double(size->y())) / 2 : 0) + double(neck_nm);
      if (std::hypot(double(p.x - at.x), double(p.y - at.y)) <= reach)
        return true;
    }
    return false;
  }
  int64_t forced_segment_width = 0; // set by add() while it lays the two pieces of a split run
  // The fat trace of a pair (first net of option PAIRS) is needed only where the pair runs: on the net's preferred
  // layer. On a dearer layer (the hop from a surface pad to its via, option NET_LAYER_COST) the net keeps its declared
  // width, so it can leave a crowded pad; at 2w+g it may find no way out beside its partner's pad.
  mutable std::vector<int8_t> pair_fat_flag;
  bool pair_thin_layer(uint32_t n, uint32_t layers) const {
    if (pair_fat_flag.empty()) {
      const auto nets = candidate.db->design->nets();
      pair_fat_flag.assign(nets->size(), 0);
      for (uint32_t i = 0; i < nets->size(); ++i)
        pair_fat_flag[i] = pair_fat(nets->Get(i)->name()->str());
    }
    if (!pair_fat_flag[n] || !layers || layers == ~uint32_t(0))
      return false;
    const auto &scale = net_layer_scales(candidate.db->design, n);
    for (uint32_t l = 0; l < 32; ++l)
      if (((layers >> l) & 1) && scale[l] <= 1.0)
        return false;
    return true;
  }
  // Per-layer hard minimum width (route_net neck_min_mm, Net.neck_min_nm indexed by layer): the widest
  // entry among the layers in the mask, 0 when the net declares none. Thin inner copper (0.5 oz) carries
  // half the current of an outer layer, so a half-trunk neck that is wide enough on an outer layer is too
  // narrow there. Every width below goes through segment_width, which trace() checks for
  // clearance, so where the minimum does not fit the search uses another layer or the connection stays open.
  int64_t layer_min(int32_t net, uint32_t layers) const {
    if (net < 0)
      return 0;
    const auto v = candidate.db->design->nets()->Get(uint32_t(net))->neck_min_nm();
    if (!v)
      return 0;
    int64_t best = 0;
    for (uint32_t l = 0; l < v->size() && l < 32; ++l)
      if ((layers >> l) & 1)
        best = std::max<int64_t>(best, v->Get(l));
    return best;
  }
  // Per-layer minimum outside pad necks (route_net trunk_min_mm or derived from the power budget by
  // pcbdc.flow.trunk_minimums; Net.trunk_min_nm indexed by layer): the widest entry among the layers in the mask,
  // 0 when none. Unlike layer_min it does not apply inside a narrow neck (narrow_neck): there the ordinary neck
  // rule stays. It exists because a short run between two wide pads lies in both pads' neck zones
  // (hard_neck) and would otherwise be laid at half the trunk width, too narrow for its current.
  int64_t trunk_min(int32_t net, uint32_t layers) const {
    if (net < 0)
      return 0;
    // Per-branch backbone: while a pad of a net with per-pin branch currents is attached (or a planned task of it
    // realized), its own branch width governs instead of the net-wide minimum (BranchScope).
    if (net == branch_net && has_branches(uint32_t(net))) {
      int64_t best = 0;
      for (uint32_t l = 0; l < branch_min.size() && l < 32; ++l)
        if ((layers >> l) & 1)
          best = std::max<int64_t>(best, branch_min[l]);
      return best;
    }
    const auto v = candidate.db->design->nets()->Get(uint32_t(net))->trunk_min_nm();
    if (!v)
      return 0;
    int64_t best = 0;
    for (uint32_t l = 0; l < v->size() && l < 32; ++l)
      if ((layers >> l) & 1)
        best = std::max<int64_t>(best, v->Get(l));
    return best;
  }
  bool d_strict(uint32_t net) const { return candidate.db->design->nets()->Get(net)->branch_only_strict(); }
  // Per-branch backbone (Net.branches, computed by pcbdc.flow.branch_currents): a power net whose pins each
  // have a current. Its copper is a tree; each piece must be wide enough for the branches it carries.
  // branch_net/branch_pad/branch_min: the attachment in progress and its own width per layer (empty = none).
  // While the unguided backbone runs (branch_bookkeeping), every copper object it lays records the per-mode
  // current of the branches attached through it (carried: plain per-mode sums, no entry cap) and the object it
  // leads to towards the root (carried_up; none = a pad or copper laid before the backbone, e.g. links).
  int32_t branch_net = -1;
  uint32_t branch_pad = none;
  std::vector<int64_t> branch_min;
  bool branch_bookkeeping = false;
  // branch_leaf: the active attachment is a budgeted load branch (not an entry, current > 0), the only kind that may
  // run on a branch-only layer of its net (trace refuses that layer otherwise, in every stage). sealed: copper of a
  // branch that ran on a branch-only layer, and copper later joined to it; only zero-current pads may tap it, and
  // their copper is sealed in turn, so no second current ever reaches the branch-only run.
  bool branch_leaf = false;
  double branch_amps = 0;   // peak current of the active attachment / planned edge (via sizing)
  std::vector<uint8_t> sealed;
  std::vector<std::vector<double>> carried;
  std::vector<uint32_t> carried_up;
  bool has_branches(uint32_t net) const {
    const auto v = candidate.db->design->nets()->Get(net)->branches();
    return v && v->size();
  }
  const ir::BranchPin *branch_of(uint32_t net, uint32_t pad) const {
    const auto v = candidate.db->design->nets()->Get(net)->branches();
    if (!v || pad == none)
      return nullptr;
    for (auto b : *v)
      if (b->pad() == pad)
        return b;
    return nullptr;
  }
  double branch_peak(uint32_t net, uint32_t pad) const {
    double peak = 0;
    if (const auto b = branch_of(net, pad); b && b->amps())
      for (auto a : *b->amps())
        peak = std::max(peak, a);
    return peak;
  }
  // Sets the attachment context for its lifetime: net < 0 clears it; widths (per layer) replace the pad's own
  // BranchPin.min_nm (planned tasks carry a subtree sum).
  // leaf: -1 derives it from the pad (budgeted, not an entry, not the root); planned tasks pass it.
  // On exit the copper laid meanwhile is sealed where it ran on a branch-only layer or joined sealed copper.
  struct BranchScope {
    Evaluator &e;
    int32_t net;
    uint32_t pad;
    std::vector<int64_t> min;
    bool leaf;
    double amps;
    int32_t own_net;
    size_t before;
    BranchScope(Evaluator &e_, int32_t net_, uint32_t pad_, const std::vector<int64_t> *widths = nullptr, int leaf_ = -1,
                double edge_amps = -1)
        : e(e_), net(e_.branch_net), pad(e_.branch_pad), min(std::move(e_.branch_min)), leaf(e_.branch_leaf),
          amps(e_.branch_amps), own_net(net_), before(e_.state->copper.size()) {
      e.branch_net = net_;
      e.branch_pad = pad_;
      e.branch_min.clear();
      e.branch_leaf = false;
      e.branch_amps = net_ >= 0 ? (edge_amps >= 0 ? edge_amps : e.branch_peak(uint32_t(net_), pad_)) : 0.0;
      // A pad attached outside a plan (left over after a guided pass, or in repair) that is an entry or carries
      // no current of its own (a capacitor at a converter output) ends up on the trunk: its vias take the net's
      // trunk current (the peak at the root).
      if (net_ >= 0 && edge_amps < 0 && pad_ != none) {
        const auto b = e.branch_of(uint32_t(net_), pad_);
        if (!b || b->entry() || e.branch_amps <= 1e-9)
          e.branch_amps = std::max(e.branch_amps, e.trunk_amps(uint32_t(net_)));
      }
      if (net_ >= 0) {
        const auto b = e.branch_of(uint32_t(net_), pad_);
        if (widths)
          e.branch_min = *widths;
        else if (b && b->min_nm())
          for (auto v : *b->min_nm())
            e.branch_min.push_back(v);
        e.branch_leaf = leaf_ >= 0 ? leaf_ > 0
                                   : b && !b->entry() && e.branch_peak(uint32_t(net_), pad_) > 1e-9 &&
                                         int32_t(pad_) != e.candidate.db->design->nets()->Get(uint32_t(net_))->branch_root();
      }
    }
    ~BranchScope() {
      if (own_net >= 0)
        e.branch_seal(uint32_t(own_net), before);
      e.branch_net = net;
      e.branch_pad = pad;
      e.branch_min = std::move(min);
      e.branch_leaf = leaf;
      e.branch_amps = amps;
    }
  };
  // Via for a copper change of net: the board rules' via, raised to the via current table row (Net.branch_via_rows)
  // for the current of the active branch or planned edge (a trunk edge gets the power via when it is created; where
  // that does not fit, via() refuses the spot and the search changes layer elsewhere; never a smaller via).
  // The net's trunk current: its root (strongest entry) peak.
  double trunk_amps(uint32_t net) const {
    const auto root = candidate.db->design->nets()->Get(net)->branch_root();
    return root >= 0 ? branch_peak(net, uint32_t(root)) : 0.0;
  }
  std::pair<int64_t, int64_t> branch_via(int32_t net) const {
    auto r = candidate.db->design->rules();
    std::pair<int64_t, int64_t> size{r->via_diameter_nm(), r->via_drill_nm()};
    if (net < 0)
      return size;
    // Outside any branch context (link/local repair, other stages) a via of a net with a via table takes the
    // trunk current: that stage cannot know what the via will carry.
    const double amps = net == branch_net ? branch_amps : trunk_amps(uint32_t(net));
    if (amps <= 1e-9)
      return size;
    const auto rows = candidate.db->design->nets()->Get(uint32_t(net))->branch_via_rows();
    if (!rows)
      return size;
    for (uint32_t i = 0; i + 2 < rows->size(); i += 3)
      if (amps >= rows->Get(i) && int64_t(rows->Get(i + 1)) >= size.first)
        size = {int64_t(rows->Get(i + 1)), std::max<int64_t>(size.second, int64_t(rows->Get(i + 2)))};
    return size;
  }

  // May copper of net run on layer? A branch-only layer only for a budgeted load branch's own run (branch_leaf).
  bool branch_layer_ok(int32_t net, uint32_t layer) const {
    if (net < 0 || layer >= 32 || !candidate.db->design->nets()->Get(uint32_t(net))->branch_only_strict())
      return true;
    const auto only = candidate.db->design->nets()->Get(uint32_t(net))->branch_only_layers();
    return !((only >> layer) & 1) || (branch_net == net && branch_leaf);
  }
  // Seal copper [before, size) of net when a track of it lies on a branch-only layer or an end of it lies on sealed copper.
  void branch_seal(uint32_t net, size_t before) noexcept {
    const auto size = state->copper.size();
    const auto only = candidate.db->design->nets()->Get(net)->branch_only_layers();
    if (!only || size <= before || !candidate.db->design->nets()->Get(net)->branch_only_strict())
      return;
    if (sealed.size() > size)
      sealed.resize(size);   // ids past a rollback are no copper
    for (size_t id = before; id < sealed.size(); ++id)
      sealed[id] = 0;
    bool seal = false;
    for (size_t id = before; id < size && !seal; ++id) {
      const auto &c = state->copper[id];
      seal = c.net == int32_t(net) && !c.drill_nm && (c.layers & only);
      for (size_t old = 0; old < std::min(before, sealed.size()) && !seal; ++old) {
        const auto &o = state->copper[old];
        if (!sealed[old] || o.net != int32_t(net) || !(o.layers & c.layers))
          continue;
        for (auto q : {pcbdc_point{c.x1, c.y1}, pcbdc_point{c.x2, c.y2}}) {
          const double dx = double(o.x2 - o.x1), dy = double(o.y2 - o.y1), length = dx * dx + dy * dy;
          const double t = length > 0 ? std::clamp(((q.x - o.x1) * dx + (q.y - o.y1) * dy) / length, 0.0, 1.0) : 0.0;
          seal |= std::hypot(double(o.x1) + t * dx - double(q.x), double(o.y1) + t * dy - double(q.y)) <= double(o.width_nm) / 2;
        }
      }
    }
    if (!seal)
      return;
    sealed.resize(size, 0);
    for (size_t id = before; id < size; ++id)
      if (state->copper[id].net == int32_t(net))
        sealed[id] = 1;
  }
  // May the active branch attach to copper object ci on layer l? Rule 4: never on a branch-only layer of the net
  // (the branch may run there alone and join on another layer through a via). Rule 3: every object from ci to the
  // root (carried_up chain; only ci itself outside the backbone's bookkeeping) must be at least as wide as the
  // IPC-2221 width (branch_amp_nm * I^(1/0.725)) of what it carries plus the new branch, per mode. Vias must
  // have the via table's drill for that sum (Net.branch_via_rows); objects lying in a narrow pad neck keep the neck rule.
  bool branch_tap(uint32_t net, size_t ci, uint32_t l) const {
    const auto n = candidate.db->design->nets()->Get(net);
    if (l < 32 && ((n->branch_only_layers() >> l) & 1))
      return false;
    const auto b = branch_of(net, branch_pad);
    const auto per_amp = n->branch_amp_nm();
    if (!b || !b->amps() || !per_amp)
      return true;
    std::vector<double> amps(b->amps()->begin(), b->amps()->end());
    if (std::all_of(amps.begin(), amps.end(), [](double a) { return a <= 1e-9; }))
      return true;
    auto fits = [&](size_t id, bool sum) {
      const auto &c = state->copper[id];
      if (c.drill_nm) {
        // A via is rated by the via current table (Net.branch_via_rows): it fits when its drill is at least the
        // row's drill for what it would carry (no rows: the net's via size is not checked against current).
        const auto rows = n->branch_via_rows();
        if (!rows)
          return true;
        double peak = 0;
        for (size_t m = 0; m < amps.size(); ++m)
          peak = std::max(peak, amps[m] + (sum && id < carried.size() && m < carried[id].size() ? carried[id][m] : 0.0));
        int64_t drill = 0;
        for (uint32_t i = 0; i + 2 < rows->size(); i += 3)
          if (peak >= rows->Get(i))
            drill = std::max<int64_t>(drill, int64_t(rows->Get(i + 2)));
        return c.drill_nm >= drill;
      }
      uint32_t layer = 0;
      while (layer < 32 && !((c.layers >> layer) & 1))
        ++layer;
      if (layer >= per_amp->size())
        return true;
      double peak = 0;
      for (size_t m = 0; m < amps.size(); ++m)
        peak = std::max(peak, amps[m] + (sum && id < carried.size() && m < carried[id].size() ? carried[id][m] : 0.0));
      const auto need = int64_t(std::ceil(per_amp->Get(layer) * std::pow(peak, 1.0 / 0.725)));
      if (c.width_nm >= need)
        return true;
      const uint32_t mask = uint32_t(1) << layer;
      return inside_necks(pcbdc_point{c.x1, c.y1}, pcbdc_point{c.x2, c.y2}, net, mask, need);
    };
    if (!branch_bookkeeping)
      return fits(ci, false);
    size_t steps = 0;
    for (auto id = uint32_t(ci); id != none && steps++ <= state->copper.size(); id = id < carried_up.size() ? carried_up[id] : none)
      if (!fits(id, true))
        return false;
    return true;
  }
  // After pad's branch attached (new copper [before, size)): the new objects carry its current and lead, in laid
  // order (source to target), to the object the path ended on; that object and its chain to the root add it.
  void branch_charge(uint32_t net, uint32_t pad, size_t before, const std::vector<Goal> &targets) {
    const auto size = state->copper.size();
    if (size <= before)
      return;
    std::vector<double> amps;
    if (const auto b = branch_of(net, pad); b && b->amps())
      amps.assign(b->amps()->begin(), b->amps()->end());
    carried.resize(size);
    carried_up.resize(size, none);
    uint32_t attach = none;
    const auto last = state->copper[size - 1];
    for (const auto &t : targets) {
      if (!((last.layers >> t.layer) & 1))
        continue;
      const bool hit = (last.x1 == t.point.x && last.y1 == t.point.y) || (last.x2 == t.point.x && last.y2 == t.point.y);
      if (!hit)
        continue;
      for (size_t id = 0; id < before && attach == none; ++id) {
        const auto &c = state->copper[id];
        if (c.net != int32_t(net) || !((c.layers >> t.layer) & 1))
          continue;
        const double dx = double(c.x2 - c.x1), dy = double(c.y2 - c.y1), length = dx * dx + dy * dy;
        const double s = length > 0 ? std::clamp(((t.point.x - c.x1) * dx + (t.point.y - c.y1) * dy) / length, 0.0, 1.0) : 0.0;
        if (std::hypot(double(c.x1) + s * dx - double(t.point.x), double(c.y1) + s * dy - double(t.point.y)) <= 2.0)
          attach = uint32_t(id);
      }
      break;
    }
    for (size_t id = before; id < size; ++id) {
      carried[id] = amps;
      carried_up[id] = id + 1 < size ? uint32_t(id + 1) : attach;
    }
    size_t steps = 0;
    for (auto id = attach; id != none && steps++ <= size; id = carried_up[id]) {
      auto &c = carried[id];
      if (c.size() < amps.size())
        c.resize(amps.size(), 0.0);
      for (size_t m = 0; m < amps.size(); ++m)
        c[m] += amps[m];
    }
  }
  // Planned power tasks (co-routed plans, realize_allocations): a net's planned pad-to-pad edges form a tree rooted
  // at Net.branch_root; each edge carries the per-mode sum of the branches beyond it. task -> (own width per layer:
  // max of the far pad's own width and the IPC-2221 width of that sum; flags: 1 = the sum exceeds the far pad's own, 2 = far pad zero-current, entry or off the tree; strict only).
  std::map<uint32_t, std::pair<std::vector<int64_t>, int>> planned_branch_widths(const std::vector<ExactAllocation> &plans,
                                                                              std::map<uint32_t, double> *edge_amps = nullptr) const {
    std::map<uint32_t, std::pair<std::vector<int64_t>, int>> out;
    const auto d = candidate.db->design;
    std::map<uint32_t, std::vector<std::tuple<uint32_t, uint32_t, uint32_t>>> edges;
    for (const auto &p : plans)
      if (p.b != none && has_branches(p.net))
        edges[p.net].emplace_back(p.a, p.b, p.task);
    for (const auto &entry : edges) {
      const uint32_t net = entry.first;   // a plain variable: lambdas below capture it
      const auto &list = entry.second;
      const auto n = d->nets()->Get(net);
      const auto per_amp = n->branch_amp_nm();
      size_t modes = 0;
      for (auto b : *n->branches())
        modes = std::max<size_t>(modes, b->amps() ? b->amps()->size() : 0);
      std::map<uint32_t, std::vector<std::pair<uint32_t, uint32_t>>> adjacent;
      for (const auto &[a, b, t] : list) {
        adjacent[a].push_back({b, t});
        adjacent[b].push_back({a, t});
      }
      std::map<uint32_t, uint32_t> parent;
      std::vector<uint32_t> order;
      if (n->branch_root() >= 0) {
        order.push_back(uint32_t(n->branch_root()));
        parent[uint32_t(n->branch_root())] = none;
      }
      for (size_t i = 0; i < order.size(); ++i)
        for (const auto &[w, t] : adjacent[order[i]])
          if (!parent.contains(w)) {
            parent[w] = order[i];
            order.push_back(w);
          }
      std::map<uint32_t, std::vector<double>> sum;
      for (auto it = order.rbegin(); it != order.rend(); ++it) {
        auto &s = sum[*it];
        s.resize(modes, 0.0);
        if (const auto b = branch_of(net, *it); b && b->amps())
          for (uint32_t m = 0; m < b->amps()->size() && m < modes; ++m)
            s[m] += b->amps()->Get(m);
        if (parent[*it] != none) {
          auto &up = sum[parent[*it]];
          up.resize(modes, 0.0);
          for (size_t m = 0; m < modes; ++m)
            up[m] += s[m];
        }
      }
      auto own = [&](uint32_t pad, std::vector<int64_t> &w) {
        if (const auto b = branch_of(net, pad); b && b->min_nm())
          for (uint32_t l = 0; l < b->min_nm()->size(); ++l) {
            if (w.size() <= l)
              w.resize(l + 1, 0);
            w[l] = std::max<int64_t>(w[l], b->min_nm()->Get(l));
          }
      };
      for (const auto &[a, b, t] : list) {
        auto &[w, shared] = out[t];
        const auto pa = parent.find(a), pb = parent.find(b);
        const uint32_t child = pa != parent.end() && pa->second == b ? a : pb != parent.end() && pb->second == a ? b : none;
        if (child == none) {   // outside the rooted tree: the larger own width of the two ends; no leaf
          own(a, w);
          own(b, w);
          shared |= 2;
          continue;
        }
        own(child, w);
        double peak = 0;
        for (auto v : sum[child])
          peak = std::max(peak, v);
        if (edge_amps)
          (*edge_amps)[t] = std::max((*edge_amps)[t], peak);
        // Not a leaf branch (may not run on a branch-only layer): it carries more than its far pad's own current,
        // or that pad carries none (a capacitor on the trunk), or the far pad is an entry.
        const auto far = branch_of(net, child);
        // Bit 1 (refused on a branch-only layer by default): carries several branches AND that sum does not fit
        // there within the preferred width (the global planner's classify uses the same test, so they agree).
        bool too_wide = false;
        const auto preferred = std::max(n->preferred_width_nm(), n->width_nm());
        for (uint32_t l = 0; per_amp && l < per_amp->size() && l < 32; ++l)
          if (((n->branch_only_layers() >> l) & 1) && per_amp->Get(l) * std::pow(peak, 1.0 / 0.725) > double(preferred))
            too_wide = true;
        if (peak > branch_peak(net, child) + 1e-9 && too_wide)
          shared |= 1;
        if (branch_peak(net, child) <= 1e-9 || (far && far->entry()))
          shared |= 2;   // zero-current or entry far pad (strict rule only)
        if (per_amp)
          for (uint32_t l = 0; l < per_amp->size(); ++l) {
            if (w.size() <= l)
              w.resize(l + 1, 0);
            if (per_amp->Get(l) > 0 && peak > 0)
              w[l] = std::max<int64_t>(w[l], int64_t(std::ceil(per_amp->Get(l) * std::pow(peak, 1.0 / 0.725) / 10'000.0)) * 10'000);
          }
      }
    }
    return out;
  }
  // A narrow neck (for trunk_min): p lies in the hard_neck zone (pad half-diagonal + 1 mm tail, or the fanout
  // rings + 1 mm, or the pair tail) of one of the net's pads whose smaller side is below the minimum, on that
  // pad's own copper layers only (a pad absent from the layer needs no neck there). A pad at least as wide as
  // the minimum takes it directly, so its zone (the half-trunk neck of wide pads included) is not a neck here.
  bool narrow_neck(pcbdc_point p, uint32_t n, uint32_t layers, int64_t minimum) const {
    hard_neck(p, n, layers); // builds the zone list
    for (const auto &q : hard_necks[n])
      if (q[2] > 0 && (uint32_t(q[4]) & layers) && q[5] < double(minimum) &&
          std::hypot(double(p.x) - q[0], double(p.y) - q[1]) <= q[2])
        return true;
    return false;
  }
  // The whole of a straight run a-b lies in narrow necks: both ends and the 63 points between them.
  bool inside_necks(pcbdc_point a, pcbdc_point b, uint32_t n, uint32_t mask, int64_t minimum) const {
    for (int k = 0; k <= 64; ++k)
      if (!narrow_neck(pcbdc_point{a.x + std::llround(double(b.x - a.x) * k / 64), a.y + std::llround(double(b.y - a.y) * k / 64)}, n, mask, minimum))
        return false;
    return true;
  }
  // The part of a straight run a-b outside narrow necks, when a or b lies in one and some of the run lies
  // outside: p1/p2 are the first/last points outside (64 samples, boundaries bisected). False otherwise (both
  // ends outside: the whole run is held to the minimum; all of it inside: a neck).
  bool neck_exit(pcbdc_point a, pcbdc_point b, uint32_t n, uint32_t mask, int64_t minimum, pcbdc_point &p1, pcbdc_point &p2) const {
    auto along = [&](double s) { return pcbdc_point{a.x + std::llround(double(b.x - a.x) * s), a.y + std::llround(double(b.y - a.y) * s)}; };
    auto inside = [&](double s) { return narrow_neck(along(s), n, mask, minimum); };
    const int samples = 64;
    const bool ia = inside(0), ib = inside(1);
    if (!ia && !ib)
      return false;
    int first = ia ? -1 : 0, last = ib ? -1 : samples;
    for (int k = 1; k < samples; ++k)
      if (!inside(double(k) / samples)) {
        if (first < 0) first = k;
        last = std::max(last, k);
      }
    if (!ib && first < 0)
      first = samples;
    if (!ia && last < 0)
      last = 0;
    if (first < 0 || last < 0)
      return false;
    if (first == 0)
      p1 = a;
    else {
      double lo = double(first - 1) / samples, hi = double(first) / samples;
      for (int step = 0; step < 24; ++step) {
        const double mid = (lo + hi) / 2;
        (inside(mid) ? lo : hi) = mid;
      }
      p1 = along(hi);
    }
    if (last == samples)
      p2 = b;
    else {
      double lo = double(last) / samples, hi = double(last + 1) / samples;
      for (int step = 0; step < 24; ++step) {
        const double mid = (lo + hi) / 2;
        (inside(mid) ? hi : lo) = mid;
      }
      p2 = along(lo);
    }
    return true;
  }
  int64_t segment_width(pcbdc_point a, pcbdc_point b, int32_t net, uint32_t layers = ~uint32_t(0)) const {
    const auto width = std::max(base_segment_width(a, b, net, layers), layer_min(net, layers));
    const auto minimum = trunk_min(net, layers);
    if (minimum > width && !narrow_neck(a, uint32_t(net), layers, minimum) && !narrow_neck(b, uint32_t(net), layers, minimum))
      return minimum;
    return width;
  }
  int64_t base_segment_width(pcbdc_point a, pcbdc_point b, int32_t net, uint32_t layers) const {
    if (forced_segment_width)
      return forced_segment_width;
    if (net == neck_net && (near_net_pad(a, net) || near_net_pad(b, net)))
      return candidate.db->design->nets()->Get(static_cast<uint32_t>(net))->width_nm();
    if (net >= 0 && hard_trunk(uint32_t(net)) && pair_thin_layer(uint32_t(net), layers))
      return candidate.db->design->nets()->Get(static_cast<uint32_t>(net))->width_nm();
    if (net >= 0 && hard_trunk(uint32_t(net)))
    {
      const auto na = hard_neck(a, uint32_t(net), layers), nb = hard_neck(b, uint32_t(net), layers);
      const auto floor = hard_floor(uint32_t(net));
      const auto zone = na && nb ? std::min(na, nb) : na ? na : nb;
      if (zone)
        return std::min(zone, floor);
      return std::max(net_width(net), floor);
    }
    return net_width(net);
  }
  // ---- Laying copper ----
  // trace() and via() ask whether a track or via of a net is allowed at a place (layer rules,
  // then clear() at the width the rules above give). add() appends the copper to the state and
  // its index, splitting a run where its width changes between a neck and the trunk.
  //
  // Declared links (Board.link): while the Python flow routes one, option ROUTE_LAYER names the only layer
  // tracks may use and no via is allowed, so the connection stays on that layer or is not made.
  int32_t link_layer = [this] {
    const char *v = pcbdc::option("ROUTE_LAYER");
    if (!v || !*v)
      return -1;
    const auto layers = candidate.db->design->layers();
    for (uint32_t l = 0; l < layers->size(); ++l)
      if (layers->Get(l)->name()->str() == v)
        return int32_t(l);
    return -2; // unknown name: nothing may be routed
  }();
  bool trace(pcbdc_point a, pcbdc_point b, uint32_t layer, int32_t net) {
    if (link_layer != -1 && int32_t(layer) != link_layer)
      return false;
    // Branch-only layer of a net with per-pin currents: only a budgeted load branch's own run (every stage).
    if (!branch_layer_ok(net, layer))
      return false;
    const uint32_t mask = uint32_t(1) << layer;
    if (!clear(a, b, mask, segment_width(a, b, net, mask), net))
      return false;
    // A run leaving a narrow neck is checked at the neck width as a whole and at trunk_min where it is
    // outside the neck: add() lays that part no thinner, so a run that fits only thin there is refused.
    pcbdc_point p1, p2;
    const auto minimum = trunk_min(net, mask);
    if (minimum > 0 && neck_exit(a, b, uint32_t(net), mask, minimum, p1, p2))
      return clear(p1, p2, mask, minimum, net);
    return true;
  }
  bool via(pcbdc_point p, int32_t net) {
    if (link_layer != -1)
      return false;
    const auto size = branch_via(net);
    return clear(p, p, full_layers, size.first, net, size.second);
  }
  void add(pcbdc_point a, pcbdc_point b, uint32_t layer, int32_t net,
           bool is_via = false) {
    if (!is_via && a.x == b.x && a.y == b.y)
      return;
    // trunk_min: a run with an end in a narrow neck is laid as the neck (the neck width, up to the zone
    // boundary) and the part outside at no less than the minimum (checked by trace()); the outside part is
    // then split as below like any run.
    if (!is_via && net >= 0 && !forced_segment_width) {
      const uint32_t mask = uint32_t(1) << layer;
      const auto minimum = trunk_min(net, mask);
      pcbdc_point p1, p2;
      if (minimum > 0 && neck_exit(a, b, uint32_t(net), mask, minimum, p1, p2) &&
          !(p1.x == a.x && p1.y == a.y && p2.x == b.x && p2.y == b.y)) {
        auto neck = [&](pcbdc_point u, pcbdc_point v) {
          if (u.x == v.x && u.y == v.y)
            return;
          forced_segment_width = segment_width(u, v, net, mask);
          add(u, v, layer, net);
          forced_segment_width = 0;
        };
        neck(a, p1);
        if (p1.x != p2.x || p1.y != p2.y) {
          if (clear(p1, p2, mask, segment_width(p1, p2, net, mask), net))
            add(p1, p2, layer, net);
          else {
            forced_segment_width = minimum;
            add(p1, p2, layer, net);
            forced_segment_width = 0;
          }
        }
        neck(p2, b);
        return;
      }
    }
    // A straight run of a floor-width net that starts in a pad's neck zone and ends outside it is two
    // pieces: the neck inside the zone, the trunk beyond. Laid as one piece, the whole run would take the
    // neck width, however long it is.
    if (!is_via && net >= 0 && !forced_segment_width && hard_trunk(uint32_t(net)) && !pair_thin_layer(uint32_t(net), uint32_t(1) << layer)) {
      const uint32_t mask = uint32_t(1) << layer;
      const auto na = hard_neck(a, uint32_t(net), mask), nb = hard_neck(b, uint32_t(net), mask);
      if (na != 0 && nb != 0) {
        // Both ends in a neck zone (one straight run from pad to pad): neck, trunk, neck where the run leaves the
        // zones in between and the trunk piece is clear at full width. Laid as one piece, the whole run would
        // take the neck width (and a pair's trace would have nothing wide left to split).
        auto along = [&](double s) { return pcbdc_point{a.x + std::llround(double(b.x - a.x) * s), a.y + std::llround(double(b.y - a.y) * s)}; };
        const int samples = 64;
        int first_out = -1, last_out = -1;
        for (int k = 1; k < samples; ++k)
          if (!hard_neck(along(double(k) / samples), uint32_t(net), mask)) {
            if (first_out < 0) first_out = k;
            last_out = k;
          }
        if (first_out >= 0) {
          double lo = double(first_out - 1) / samples, hi = double(first_out) / samples;
          for (int step = 0; step < 20; ++step) {
            const double mid = (lo + hi) / 2;
            (hard_neck(along(mid), uint32_t(net), mask) ? lo : hi) = mid;
          }
          const pcbdc_point p1 = along(hi);
          lo = double(last_out) / samples, hi = double(last_out + 1) / samples;
          for (int step = 0; step < 20; ++step) {
            const double mid = (lo + hi) / 2;
            (hard_neck(along(mid), uint32_t(net), mask) ? hi : lo) = mid;
          }
          const pcbdc_point p2 = along(lo);
          const int64_t wide = std::max({net_width(net), hard_floor(uint32_t(net)), trunk_min(net, mask)});
          if ((p1.x != p2.x || p1.y != p2.y) && (p1.x != a.x || p1.y != a.y) && (p2.x != b.x || p2.y != b.y) && clear(p1, p2, mask, wide, net)) {
            forced_segment_width = std::min<int64_t>(na, hard_floor(uint32_t(net)));
            add(a, p1, layer, net);
            forced_segment_width = wide;
            add(p1, p2, layer, net);
            forced_segment_width = std::min<int64_t>(nb, hard_floor(uint32_t(net)));
            add(p2, b, layer, net);
            forced_segment_width = 0;
            return;
          }
        }
      }
      if ((na != 0) != (nb != 0)) {
        pcbdc_point inside = na ? a : b, outside = na ? b : a;
        for (int step = 0; step < 24; ++step) {
          const pcbdc_point mid{(inside.x + outside.x) / 2, (inside.y + outside.y) / 2};
          if (hard_neck(mid, uint32_t(net), mask)) inside = mid;
          else outside = mid;
        }
        const pcbdc_point from = na ? a : b, to = na ? b : a;
        // The run was checked at the neck width; the trunk piece is laid wide only where that is clear too
        // (a wide piece beside a connector's next pin would violate clearance). The split point moves out
        // from the zone boundary in 0.5 mm steps until the rest of the run is clear at trunk width.
        const int64_t wide = std::max({net_width(net), hard_floor(uint32_t(net)), trunk_min(net, mask)});
        const double run = std::hypot(double(to.x - inside.x), double(to.y - inside.y));
        bool split = false;
        for (int k = 0; k <= 12 && !split && run > 0; ++k) {
          const double along = std::min(run - 1000.0, k * 500'000.0);
          if (along < 0)
            break;
          const pcbdc_point at{inside.x + std::llround(double(to.x - inside.x) * along / run), inside.y + std::llround(double(to.y - inside.y) * along / run)};
          if ((at.x != from.x || at.y != from.y) && (at.x != to.x || at.y != to.y) && clear(at, to, mask, wide, net)) {
            inside = at;
            split = true;
          }
          if (along >= run - 1000.0)
            break;
        }
        if (split) {
          forced_segment_width = std::min<int64_t>(na ? na : nb, hard_floor(uint32_t(net)));
          add(from, inside, layer, net);
          forced_segment_width = wide;
          add(inside, to, layer, net);
          forced_segment_width = 0;
          return;
        }
      }
    }
    auto d = candidate.db->design;
    auto rules = d->rules(); (void)rules;
    pcbdc_copper copper{
        a.x,
        a.y,
        b.x,
        b.y,
        is_via ? branch_via(net).first : segment_width(a, b, net, uint32_t(1) << layer),
        is_via ? branch_via(net).second : 0,
        net,
        is_via ? full_layers : uint32_t(1) << layer};
    if (is_via)
      for (const auto &c : state->copper)
        if (c.net == net && c.drill_nm && c.x1 == a.x && c.y1 == a.y)
          return;
    // A new route may run exactly along an escape that package access owns. The existing
    // record is kept and no duplicate is added: one piece of copper must not appear as two
    // records. Duplicates already present in inherited copper are left as they are.
    if (!is_via) {
      const auto key = copper_key(copper);
      bool present = false;
      const auto radius = copper.width_nm / 2 + 2;
      Bounds area{std::min(a.x, b.x) - radius, std::min(a.y, b.y) - radius,
                  std::max(a.x, b.x) + radius, std::max(a.y, b.y) + radius};
      state->index.cells(area, copper.layers, [&](size_t cell) {
        if (present)
          return;
        const auto &page = state->index.pages[cell / 64];
        if (!page || !page->cells[cell % 64])
          return;
        for (auto id : *page->cells[cell % 64])
          if ((copper_enabled.empty() || copper_enabled[id]) &&
              copper_key(state->copper[id]) == key) {
            present = true;
            break;
          }
      });
      if (present)
        return;
    }
    require(state->copper.size() < 1'000'000, "Copper object budget exceeded");
    state->index.insert(copper, static_cast<uint32_t>(state->copper.size()));
    state->copper.push_back(copper);
    goal_graph.reset();
  }
  // ---- Goals ----
  // Where a pad may attach: the net's root pad and copper of the net already connected to it
  // (goals), or for a net with a trunk pour the pour's landing points and copper joined to
  // them (trunk_landings, trunk_goals).
  std::vector<Goal> goals(uint32_t net, pcbdc_point source, uint32_t allowed,
                          bool rooted_only = false) {
    std::vector<Goal> result;
    auto root = state->roots[net];
    auto d = candidate.db->design;
    if (root != none) {
      auto p = candidate.pad(root);
      auto mask = d->pads()->Get(root)->copper_layers() & allowed;
      for (uint32_t l = 0; l < d->layers()->size(); ++l)
        if (mask & (uint32_t(1) << l))
          result.push_back({p, l});
    }
    // Copper laid from a plan may not be connected to the root yet. Only copper that
    // reaches the root is a target; a pad's own escape is not part of the tree.
    const bool allocated = rooted_only ||
                           (guided && !exact_allocations(candidate).empty());
    if (allocated && !goal_graph)
      goal_graph = audit_connectivity(candidate, *state, false, cancel);
    // Per-branch backbone: an attachment in progress taps only copper that may carry it (branch_tap).
    const bool tapping = branch_net == static_cast<int32_t>(net) && has_branches(net);
    // Sealed copper (a branch-only run and what joined it) takes only zero-current pads.
    const bool zero_current = tapping && branch_peak(net, branch_pad) <= 1e-9 &&
                              !(branch_of(net, branch_pad) && branch_of(net, branch_pad)->entry());
    for (size_t ci = 0; ci < state->copper.size(); ++ci) {
      const auto &c = state->copper[ci];
      if (ci < sealed.size() && sealed[ci] && !zero_current)
        continue;
      if (allocated && (root == none || !goal_graph->verified ||
                        goal_graph->components[d->pads()->size() + ci] !=
                            goal_graph->components[root]))
        continue;
      if (c.net == static_cast<int32_t>(net)) {
        const auto dx = geo::Real(c.x2 - c.x1), dy = geo::Real(c.y2 - c.y1),
                   length = dx * dx + dy * dy;
        const auto t =
            length
                ? std::clamp(((source.x - c.x1) * dx + (source.y - c.y1) * dy) /
                                 length,
                             geo::Real(0), geo::Real(1))
                : 0;
        pcbdc_point p{std::llround(c.x1 + t * dx), std::llround(c.y1 + t * dy)};
        for (uint32_t l = 0; l < d->layers()->size(); ++l)
          if ((c.layers & allowed & (uint32_t(1) << l)) && (!tapping || branch_tap(net, ci, l)))
            result.push_back({p, l});
      }
    }
    auto distance = [&](const Goal &p) {
      return geo::square(geo::Real(p.point.x - source.x)) +
             geo::square(geo::Real(p.point.y - source.y));
    };
    std::sort(result.begin(), result.end(), [&](const Goal &a, const Goal &b) {
      const auto ad = distance(a), bd = distance(b);
      if (ad != bd)
        return ad < bd;
      if (a.layer != b.layer)
        return a.layer < b.layer;
      if (a.point.x != b.point.x)
        return a.point.x < b.point.x;
      return a.point.y < b.point.y;
    });
    result.erase(std::unique(result.begin(), result.end(),
                             [](const Goal &a, const Goal &b) {
                               return a.layer == b.layer &&
                                      a.point.x == b.point.x &&
                                      a.point.y == b.point.y;
                             }),
                 result.end());
    const size_t goal_cap =
        (options.search_flags & PCBDC_SEARCH_WIDE_GOALS) ? 128 : 32;
    if (result.size() > goal_cap) {
      std::vector<Goal> selected;
      uint32_t layers = 0;
      for (const auto &goal : result)
        if (!(layers & (uint32_t(1) << goal.layer))) {
          selected.push_back(goal);
          layers |= uint32_t(1) << goal.layer;
        }
      for (const auto &goal : result) {
        if (selected.size() >= goal_cap)
          break;
        if (std::none_of(selected.begin(), selected.end(), [&](const Goal &p) {
              return p.layer == goal.layer && p.point.x == goal.point.x &&
                     p.point.y == goal.point.y;
            }))
          selected.push_back(goal);
      }
      result = std::move(selected);
    }
    return result;
  }
  // Track backbone of a net with a trunk pour: the pour is the root of the tree. Targets
  // are landing points inside the net's trunk pours on their own layer (1 mm grid, inset by
  // a via or track end plus the minimum fill width) and copper already joined to a landing,
  // so that distant pads share trunks. The audit here never counts the fill as a
  // connection; the KiCad check proves it.
  std::vector<pcbdc_point> trunk_landings(uint32_t net, uint32_t &layers) const {
    std::vector<pcbdc_point> result;
    layers = 0;
    const auto d = candidate.db->design;
    if (!d->planes())
      return result;
    const auto reach = std::max<int64_t>(d->rules()->via_diameter_nm(),
                                         d->nets()->Get(net)->preferred_width_nm()) / 2;
    for (auto plane : *d->planes()) {
      if (!plane->trunk() || plane->net() != net)
        continue;
      layers |= uint32_t(1) << plane->layer();
      const auto margin = geo::Real(reach + plane->min_thickness_nm());
      int64_t x1 = INT64_MAX, y1 = INT64_MAX, x2 = INT64_MIN, y2 = INT64_MIN;
      for (auto v : *plane->outline()->vertices()) {
        x1 = std::min(x1, v->x()), y1 = std::min(y1, v->y());
        x2 = std::max(x2, v->x()), y2 = std::max(y2, v->y());
      }
      for (int64_t y = y1 + 500'000; y < y2; y += 1'000'000)
        for (int64_t x = x1 + 500'000; x < x2; x += 1'000'000)
          if (plane_interior(plane, {geo::Real(x), geo::Real(y)}, margin))
            result.push_back({x, y});
    }
    return result;
  }
  std::vector<Goal> trunk_goals(uint32_t net, pcbdc_point source, uint32_t allowed) {
    std::vector<Goal> result;
    const auto d = candidate.db->design;
    uint32_t pour_layers = 0;
    auto landings = trunk_landings(net, pour_layers);
    auto distance = [&](pcbdc_point p) {
      return geo::square(geo::Real(p.x - source.x)) + geo::square(geo::Real(p.y - source.y));
    };
    std::sort(landings.begin(), landings.end(), [&](pcbdc_point a, pcbdc_point b) {
      const auto ad = distance(a), bd = distance(b);
      return ad != bd ? ad < bd : (a.x != b.x ? a.x < b.x : a.y < b.y);
    });
    landings.resize(std::min<size_t>(landings.size(), 12));
    for (auto at : landings)
      for (uint32_t l = 0; l < d->layers()->size(); ++l)
        if (pour_layers & allowed & (uint32_t(1) << l))
          result.push_back({at, l});
    if (!goal_graph)
      goal_graph = audit_connectivity(candidate, *state, false, cancel);
    if (goal_graph->verified) {
      // Components that reach a trunk pour: a pad or copper end on its layer
      // inside the outline.
      const auto np = d->pads()->size();
      std::set<uint32_t> joined;
      for (auto plane : *d->planes()) {
        if (!plane->trunk() || plane->net() != net)
          continue;
        const auto bit = uint32_t(1) << plane->layer();
        for (auto j = candidate.db->net_offsets[net]; j < candidate.db->net_offsets[net + 1]; ++j) {
          const auto pad = candidate.db->net_pads[j];
          const auto at = candidate.pad(pad);
          if ((d->pads()->Get(pad)->copper_layers() & bit) &&
              plane_interior(plane, {geo::Real(at.x), geo::Real(at.y)}, 0))
            joined.insert(goal_graph->components[pad]);
        }
        for (size_t ci = 0; ci < state->copper.size(); ++ci) {
          const auto &c = state->copper[ci];
          if (c.net == static_cast<int32_t>(net) && (c.layers & bit) &&
              (plane_interior(plane, {geo::Real(c.x1), geo::Real(c.y1)}, 0) ||
               plane_interior(plane, {geo::Real(c.x2), geo::Real(c.y2)}, 0)))
            joined.insert(goal_graph->components[np + ci]);
        }
      }
      for (size_t ci = 0; ci < state->copper.size(); ++ci) {
        const auto &c = state->copper[ci];
        if (c.net != static_cast<int32_t>(net) || !joined.contains(goal_graph->components[np + ci]))
          continue;
        const auto dx = geo::Real(c.x2 - c.x1), dy = geo::Real(c.y2 - c.y1), length = dx * dx + dy * dy;
        const auto t = length ? std::clamp(((source.x - c.x1) * dx + (source.y - c.y1) * dy) / length,
                                           geo::Real(0), geo::Real(1))
                              : 0;
        pcbdc_point p{std::llround(c.x1 + t * dx), std::llround(c.y1 + t * dy)};
        for (uint32_t l = 0; l < d->layers()->size(); ++l)
          if (c.layers & allowed & (uint32_t(1) << l))
            result.push_back({p, l});
      }
    }
    std::sort(result.begin(), result.end(), [&](const Goal &a, const Goal &b) {
      const auto ad = distance(a.point), bd = distance(b.point);
      if (ad != bd) return ad < bd;
      if (a.layer != b.layer) return a.layer < b.layer;
      return a.point.x != b.point.x ? a.point.x < b.point.x : a.point.y < b.point.y;
    });
    if (result.size() > 32)
      result.resize(32);
    return result;
  }
  // ---- Package access ----
  // joint_access() gives each surface-mount pad of a net still to be routed a set of escape
  // choices (short rays from the pad, with and without a via). Per component it then searches
  // for one choice per pad such that the choices fit together, and moves the chosen one to the
  // front of each pad's list. Nothing is laid here: the maze search starts from these choices.
  // report_access_losses() notes when new copper takes away a pad's remaining choices.
  bool choice_clear(const AccessChoice &choice, int32_t net) {
    for (size_t i = 1; i < choice.path.size(); ++i) {
      auto a = choice.path[i - 1], b = choice.path[i];
      if (!(a.layer == b.layer ? trace(a.point, b.point, a.layer, net)
                               : via(a.point, net)))
        return false;
    }
    return true;
  }
  bool pending(uint32_t net) const {
    if ((flags & PCBDC_ROUTE_BACKBONE_ONLY) && !candidate.db->design->nets()->Get(net)->require_explicit_copper()) return false;
    for (auto p = candidate.db->net_offsets[net];
         p < candidate.db->net_offsets[net + 1]; ++p)
      if (!state->connected[candidate.db->net_pads[p]])
        return true;
    return false;
  }
  void joint_access() {
    auto started = std::chrono::steady_clock::now();
    Hash context;
    context.add(state->pose_digest.data(), state->pose_digest.size());
    physical_routing_hash(context, state);
    access_context = context.finish();
    struct Timing {
      RouteState &state;
      std::chrono::steady_clock::time_point started;
      ~Timing() {
        state.access_s += std::chrono::duration<double>(
                              std::chrono::steady_clock::now() - started)
                              .count();
      }
    } timing{*state, started};
    const auto d = candidate.db->design;
    accesses.resize(d->pads()->size());
    planning_access = true;
    static constexpr std::array<std::array<int, 2>, 8> rays{{{{1, 0}},
                                                             {{0, 1}},
                                                             {{-1, 0}},
                                                             {{0, -1}},
                                                             {{1, 1}},
                                                             {{-1, 1}},
                                                             {{-1, -1}},
                                                             {{1, -1}}}};
    for (auto component : *d->components()) {
      budget();
      std::vector<uint32_t> ids;
      for (uint32_t id = component->first_pad();
           id < component->first_pad() + component->pad_count(); ++id) {
        auto raw = d->pads()->Get(id);
        if (raw->net() < 0 || raw->kind() != ir::PadType::Smd)
          continue;
        auto n = static_cast<uint32_t>(raw->net());
        if (candidate.db->net_offsets[n + 1] - candidate.db->net_offsets[n] <
                2 ||
            !pending(n))
          continue;
        ids.push_back(id);
        auto spatial = candidate.spatial(raw->component() / page_size);
        const auto &pad = spatial->prepared[id - spatial->first_pad];
        auto source = candidate.pad(id);
        auto allowed = d->nets()->Get(n)->allowed_layers() & signal_layers;
        std::vector<AccessChoice> wire, vias;
        const auto base = std::max(pad.hx, pad.hy) +
                          geo::Real(d->rules()->via_diameter_nm()) / 2 +
                          d->rules()->same_net_pad_clearance_nm() +
                          options.grid_nm;
        for (auto ray : rays) {
          const auto length = std::hypot(double(ray[0]), double(ray[1]));
          for (auto extra : {0, 400000, 800000}) {
            const auto span = base + extra;
            pcbdc_point end{std::llround((source.x + ray[0] * span / length) /
                                      options.grid_nm) *
                             options.grid_nm,
                         std::llround((source.y + ray[1] * span / length) /
                                      options.grid_nm) *
                             options.grid_nm};
            const auto ex = end.x - pad.x, ey = end.y - pad.y;
            geo::Point local{pad.cs * ex - pad.sn * ey,
                             pad.sn * ex + pad.cs * ey};
            if (geo::segment_rectangle(local, local, pad.hx - pad.corner,
                                       pad.hy - pad.corner) <
                geo::square(pad.corner +
                            geo::Real(d->nets()->Get(n)->width_nm()) / 2 +
                            d->nets()->Get(n)->clearance_nm()))
              continue;
            for (uint32_t layer = 0; layer < d->layers()->size(); ++layer)
              if (raw->copper_layers() & allowed & (uint32_t(1) << layer)) {
                AccessChoice escape{{{source, layer}, {end, layer}},
                                    std::hypot(double(end.x - source.x),
                                               double(end.y - source.y))};
                if (!choice_clear(escape, static_cast<int32_t>(n)))
                  continue;
                wire.push_back(escape);
                if (via(end, static_cast<int32_t>(n)))
                  for (uint32_t other = 0; other < d->layers()->size(); ++other)
                    if (other != layer && (allowed & (uint32_t(1) << other))) {
                      auto bridge = escape;
                      bridge.path.push_back({end, other});
                      bridge.cost += double(options.via_cost_nm);
                      vias.push_back(std::move(bridge));
                    }
              }
          }
        }
        auto order = [](const auto &a, const auto &b) {
          if (a.cost != b.cost)
            return a.cost < b.cost;
          const auto &x = a.path.back(), &y = b.path.back();
          return std::tie(x.layer, x.point.x, x.point.y) <
                 std::tie(y.layer, y.point.x, y.point.y);
        };
        std::sort(wire.begin(), wire.end(), order);
        std::sort(vias.begin(), vias.end(), order);
        if (wire.size() > 8)
          wire.resize(8);
        if (vias.size() > 8)
          vias.resize(8);
        accesses[id] = std::move(wire);
        accesses[id].insert(accesses[id].end(), vias.begin(), vias.end());
        state->access_choices += accesses[id].size();
        if (accesses[id].empty())
          ++state->access_deficits;
        for (const auto &choice : accesses[id])
          for (const auto &p : choice.path)
            access_halo = std::max({access_halo, std::abs(p.point.x - source.x),
                                    std::abs(p.point.y - source.y)});
      }
      if (ids.size() < 2)
        continue;
      ++state->access_groups;
      std::stable_sort(ids.begin(), ids.end(), [&](auto a, auto b) {
        return accesses[a].size() < accesses[b].size();
      });
      const auto base_size = state->copper.size();
      const auto base_index = state->index;
      std::vector<int32_t> chosen(ids.size(), -1), best = chosen;
      size_t best_count = 0;
      uint32_t visited = 0;
      std::function<bool(size_t, size_t)> solve = [&](size_t at,
                                                      size_t assigned) {
        budget();
        ++state->access_search_nodes;
        if (++visited > 512)
          return false;
        if (assigned > best_count) {
          best_count = assigned;
          best = chosen;
        }
        if (at == ids.size())
          return assigned == ids.size();
        auto id = ids[at];
        const auto net = d->pads()->Get(id)->net();
        for (size_t choice = 0; choice < accesses[id].size(); ++choice) {
          auto size = state->copper.size();
          auto index = state->index;
          if (commit(accesses[id][choice].path, net)) {
            chosen[at] = static_cast<int32_t>(choice);
            if (solve(at + 1, assigned + 1))
              return true;
            chosen[at] = -1;
          }
          state->copper.resize(size);
          state->index = std::move(index);
        }
        return solve(at + 1, assigned);
      };
      try {
        solve(0, 0);
      } catch (...) {
        state->copper.resize(base_size);
        state->index = base_index;
        planning_access = false;
        throw;
      }
      state->copper.resize(base_size);
      state->index = base_index;
      if (best_count == ids.size())
        ++state->access_groups_complete;
      for (size_t i = 0; i < ids.size(); ++i)
        if (best[i] > 0)
          std::rotate(accesses[ids[i]].begin(),
                      accesses[ids[i]].begin() + best[i],
                      accesses[ids[i]].begin() + best[i] + 1);
    }
    planning_access = false;
    access_ready = true;
  }
  void report_access_losses(int32_t net, size_t added_from) {
    if (!access_ready || planning_access)
      return;
    // Recorded for the report only. The escape choices are a sample: losing all of them
    // does not prove the pad is blocked, so legal copper is never refused for it.
    std::vector<uint32_t> affected;
    for (size_t i = added_from; i < state->copper.size(); ++i) {
      const auto &c = state->copper[i];
      const auto halo = access_halo + c.width_nm +
                        candidate.db->design->rules()->via_diameter_nm() +
                        max_clearance + 2;
      Bounds area{std::min(c.x1, c.x2) - halo, std::min(c.y1, c.y2) - halo,
                  std::max(c.x1, c.x2) + halo, std::max(c.y1, c.y2) + halo};
      if (flags & PCBDC_ROUTE_NO_CACHE) {
        for (size_t page = 0; page < candidate.pages.size(); ++page)
          for (const auto &entry : candidate.spatial(page)->entries)
            if ((entry.layers & full_layers) && entry.bounds.meets(area))
              affected.push_back(entry.pad);
      } else {
        auto count = candidate.query(area, full_layers, pad_hits.data());
        affected.insert(affected.end(), pad_hits.begin(),
                        pad_hits.begin() + static_cast<ptrdiff_t>(count));
      }
    }
    std::sort(affected.begin(), affected.end());
    affected.erase(std::unique(affected.begin(), affected.end()),
                   affected.end());
    for (auto id : affected) {
      auto n = candidate.db->design->pads()->Get(id)->net();
      if (n < 0 || n == net || accesses[id].empty() ||
          !pending(static_cast<uint32_t>(n)))
        continue;
      bool clear = false;
      for (const auto &choice : accesses[id])
        if (choice_clear(choice, n)) {
          clear = true;
          break;
        }
      if (!clear)
        ++state->access_losses;
    }
    return;
  }
  // ---- Pattern and maze search ----
  // commit() lays a whole path or nothing. patterns() tries direct shapes from a pad to its
  // targets. maze() is the A* search on the routing grid over all layers; in a guided pass it
  // is confined to a corridor: the net's guides widened by a halo, plus the area around the
  // source and the targets. failure() records why a pad stayed open and which nets blocked it.
  bool commit(std::vector<Goal> path, int32_t net) {
    const auto compact = compact_path(path);
    const auto size = state->copper.size();
    const auto index = state->index;
    auto rollback = [&] {
      state->copper.resize(size);
      state->index = index;
    };
    try {
      for (size_t i = 1; i < compact.size(); ++i) {
        const auto a = compact[i - 1], b = compact[i];
        const bool transition = a.layer != b.layer;
        if (transition)
          require(a.point.x == b.point.x && a.point.y == b.point.y,
                  "Layer transition changes position");
        if (!(transition ? via(a.point, net)
                         : trace(a.point, b.point, a.layer, net))) {
          rollback();
          return false;
        }
        add(a.point, b.point, b.layer, net, transition);
      }
      report_access_losses(net, size);
    } catch (...) {
      rollback();
      throw;
    }
    return true;
  }
  bool patterns(pcbdc_point source, uint32_t source_layers,
                const std::vector<Goal> &targets, int32_t net) {
    const auto &layer_scale = net_layer_scales(candidate.db->design, static_cast<uint32_t>(net));
    const auto &areas = cost_areas(candidate.db->design);
    for (const auto &target : targets)
      if (source_layers & (uint32_t(1) << target.layer)) {
        // A direct pattern whose span touches a guarded area on this layer goes to the maze, which weighs the area.
        if (std::any_of(areas.begin(), areas.end(), [&](const CostArea &a) {
              return a.layer == target.layer && a.exempt != uint32_t(net) && std::min(source.x, target.point.x) <= a.x2 &&
                     std::max(source.x, target.point.x) >= a.x1 && std::min(source.y, target.point.y) <= a.y2 &&
                     std::max(source.y, target.point.y) >= a.y1; }))
          continue;
        // A net with a layer preference takes a direct pattern on a dearer layer only where a detour through
        // its preferred layer (two vias) would cost more; longer connections go to the maze, which weighs the layers.
        if (layer_scale[target.layer] > 1.0 &&
            (layer_scale[target.layer] - 1.0) * double(std::llabs(target.point.x - source.x) + std::llabs(target.point.y - source.y)) >
                2.0 * double(options.via_cost_nm))
          continue;
        ++state->patterns;
        budget();
        if (trace(source, target.point, target.layer, net)) {
          if (commit({{source, target.layer}, target}, net))
            return true;
        }
        for (auto corner : {pcbdc_point{source.x, target.point.y},
                            pcbdc_point{target.point.x, source.y}})
          if (trace(source, corner, target.layer, net) &&
              trace(corner, target.point, target.layer, net)) {
            if (commit({{source, target.layer}, {corner, target.layer}, target},
                       net))
              return true;
          }
      }
    return false;
  }
  pcbdc_point world(NodeKey key) const {
    return {int64_t(key.x) * options.grid_nm, int64_t(key.y) * options.grid_nm};
  }
  bool maze(pcbdc_point source, uint32_t source_layers,
            const std::vector<Goal> &targets, uint32_t allowed, int32_t net,
            uint32_t pad, int64_t guide_halo = -1,
            uint64_t connection_budget = UINT64_MAX,
            const Bounds *hard_window = nullptr, Goal *reached_target = nullptr) {
    Measure timing{maze_s};
    maze_outcome = "global-work-or-time-limit";
    ++state->searches;
    const auto initial_expansions = state->expansions;
    const auto &layer_scale = net_layer_scales(candidate.db->design, static_cast<uint32_t>(net));
    const auto &areas = cost_areas(candidate.db->design);
    auto in_corridor = [&](pcbdc_point at, uint32_t layer) {
      if(hard_window && (at.x<hard_window->x1 || at.x>hard_window->x2 || at.y<hard_window->y1 || at.y>hard_window->y2))return false;
      if (guide_halo < 0)
        return true;
      const auto local = std::max<int64_t>(1'200'000, guide_halo);
      if (std::abs(at.x - source.x) <= local &&
          std::abs(at.y - source.y) <= local)
        return true;
      for (auto t : targets)
        if (std::abs(at.x - t.point.x) <= local &&
            std::abs(at.y - t.point.y) <= local)
          return true;
      for (auto g : net_guides[static_cast<uint32_t>(net)])
        if ((g.via || g.layer == layer) &&
            at.x >= std::min(g.x1, g.x2) - guide_halo &&
            at.x <= std::max(g.x1, g.x2) + guide_halo &&
            at.y >= std::min(g.y1, g.y2) - guide_halo &&
            at.y <= std::max(g.y1, g.y2) + guide_halo)
          return true;
      return false;
    };
    workspace.prepare(static_cast<size_t>(std::min<uint64_t>(
        workspace.label_cap(), (options.expansion_budget - state->expansions) * 6 + 32)));
    auto heuristic = [&](pcbdc_point p) {
      double h = std::numeric_limits<double>::infinity();
      for (const auto &t : targets)
        h = std::min(
            h, std::hypot(double(t.point.x - p.x), double(t.point.y - p.y)));
      return h;
    };
    const auto gx = static_cast<int32_t>(
                   std::floor(double(source.x) / options.grid_nm)),
               gy = static_cast<int32_t>(
                   std::floor(double(source.y) / options.grid_nm));
    for (uint32_t l = 0; l < candidate.db->design->layers()->size(); ++l)
      if (source_layers & (uint32_t(1) << l))
        for (int x = 0; x < 2; ++x)
          for (int y = 0; y < 2; ++y) {
            NodeKey key{gx + x, gy + y, l};
            auto p = world(key);
            if (!in_corridor(p,l))
              continue;
            if (trace(source, p, l, net)) {
              auto label = workspace.label(
                  key,
                  std::hypot(double(p.x - source.x), double(p.y - source.y)) * layer_scale[l] * area_scale(areas, uint32_t(net), l, p.x, p.y),
                  none);
              if (label != none)
                workspace.labels[label].access = none;
              if (label != none)
                workspace.push(label, heuristic(p));
            }
          }
    for (uint32_t i = 0; i < accesses[pad].size(); ++i) {
      const auto &choice = accesses[pad][i];
      if (!choice_clear(choice, net))
        continue;
      const auto end = choice.path.back();
      if (!in_corridor(end.point,end.layer))
        continue;
      NodeKey key{static_cast<int32_t>(end.point.x / options.grid_nm),
                  static_cast<int32_t>(end.point.y / options.grid_nm),
                  end.layer};
      auto label = workspace.label(key, choice.cost, none);
      if (label != none) {
        workspace.labels[label].access = i;
        workspace.push(label, heuristic(end.point));
      }
    }
    static constexpr std::array<std::array<int, 2>, 8> steps{{{{1, 0}},
                                                              {{0, 1}},
                                                              {{-1, 0}},
                                                              {{0, -1}},
                                                              {{1, 1}},
                                                              {{1, -1}},
                                                              {{-1, 1}},
                                                              {{-1, -1}}}};
    while (!workspace.heap.empty()) {
      budget();
      if (state->expansions - initial_expansions >= connection_budget) {
        maze_outcome = "connection-work-limit";
        return false;
      }
      auto item = workspace.pop();
      const auto current = workspace.labels[item.label];
      if (item.cost != current.cost)
        continue;
      ++state->expansions;
      auto p = world(current.key);
      for (const auto &target : targets)
        if (target.layer == current.key.layer &&
            std::abs(p.x - target.point.x) <= options.grid_nm * 2 &&
            std::abs(p.y - target.point.y) <= options.grid_nm * 2 &&
            trace(p, target.point, current.key.layer, net)) {
          std::vector<NodeKey> path;
          auto parent = item.label;
          uint32_t access = none;
          while (parent != none) {
            path.push_back(workspace.labels[parent].key);
            if (workspace.labels[parent].parent == none)
              access = workspace.labels[parent].access;
            parent = workspace.labels[parent].parent;
            require(path.size() <= workspace.labels.size(),
                    "Cycle in maze parent chain");
          }
          std::reverse(path.begin(), path.end());
          std::vector<Goal> geometry =
              access == none ? std::vector<Goal>{{source, path.front().layer}}
                             : accesses[pad][access].path;
          for (const auto &node : path)
            geometry.push_back({world(node), node.layer});
          geometry.push_back(target);
          if (commit(std::move(geometry), net)) {
            maze_outcome = "connected";
            if(reached_target)*reached_target=target;
            return true;
          }
        }
      for (auto step : steps) {
        NodeKey next{current.key.x + step[0], current.key.y + step[1],
                     current.key.layer};
        auto q = world(next);
        if (!in_corridor(q, next.layer))
          continue;
        if (!trace(p, q, next.layer, net))
          continue;
        auto label = workspace.label(
            next,
            current.cost + std::hypot(double(q.x - p.x), double(q.y - p.y)) * layer_scale[next.layer] * area_scale(areas, uint32_t(net), next.layer, q.x, q.y),
            item.label);
        if (label != none)
          workspace.push(label, heuristic(q));
      }
      if ((allowed & (allowed - 1)) && via(p, net))
        for (uint32_t l = 0; l < candidate.db->design->layers()->size(); ++l)
          if (l != current.key.layer && (allowed & (uint32_t(1) << l)) &&
              in_corridor(p, l)) {
            NodeKey next{current.key.x, current.key.y, l};
            auto label = workspace.label(
                next, current.cost + double(options.via_cost_nm), item.label);
            if (label != none)
              workspace.push(label, heuristic(p));
          }
    }
    maze_outcome = "frontier-exhausted";
    return false;
  }
  void failure(uint32_t pad, const char *kind) {
    std::ostringstream out;
    out << "{\"pad\":" << pad
        << ",\"net\":" << candidate.db->design->pads()->Get(pad)->net()
        << ",\"kind\":\"" << kind << "\",\"last_maze_outcome\":\""
        << maze_outcome << "\",\"blocker_nets\":[";
    bool first = true;
    std::vector<uint32_t> conflicts;
    for (uint32_t i = 0; i < blockers.size(); ++i)
      if (blockers[i]) {
        if (!first)
          out << ',';
        first = false;
        out << i;
        conflicts.push_back(i);
      }
    out << "]}";
    detail_failures.push_back(out.str());
    std::stable_sort(conflicts.begin(), conflicts.end(),
                     [&](auto a, auto b) { return blockers[a] > blockers[b]; });
    if (!conflicts.empty() && !repair_active)
      conflict_sets.push_back({pad, std::move(conflicts)});
  }
  // ---- Guided realization ----
  // Connecting one pad along the global plan. guided_patterns() lays tracks along the net's
  // guides where the exact test allows. guided_pad() tries that first, then the maze inside the
  // guides with a halo of 0.4, 1.2 and 3 mm and finally without corridor, then once on a grid
  // of half the pitch. Each search gets a bounded share of the expansion budget.
  bool guided_patterns(uint32_t pad, const std::vector<Goal> &targets,
                       uint32_t allowed) {
    Measure timing{guide_patterns_s};
    const auto net = candidate.db->design->pads()->Get(pad)->net();
    auto source = candidate.pad(pad);
    std::vector<std::vector<Goal>> starts, ends;
    auto mask =
        candidate.db->design->pads()->Get(pad)->copper_layers() & allowed;
    for (uint32_t l = 0; l < candidate.db->design->layers()->size(); ++l)
      if (mask & (uint32_t(1) << l))
        starts.push_back({{source, l}});
    for (const auto &a : accesses[pad])
      starts.push_back(a.path);
    for (auto g : targets)
      ends.push_back({g});
    auto root = state->roots[static_cast<uint32_t>(net)];
    if (root != none)
      for (const auto &a : accesses[root])
        ends.emplace_back(a.path.rbegin(), a.path.rend());
    struct Proposal {
      std::vector<Goal> path;
      double cost;
    };
    std::vector<Proposal> proposals;
    std::vector<Guide> lanes = net_guides[static_cast<uint32_t>(net)];
    std::stable_sort(lanes.begin(), lanes.end(), [&](auto a, auto b) {
      auto distance = [&](auto g) {
        return std::abs(source.x - std::clamp(source.x, std::min(g.x1, g.x2),
                                              std::max(g.x1, g.x2))) +
               std::abs(source.y - std::clamp(source.y, std::min(g.y1, g.y2),
                                              std::max(g.y1, g.y2)));
      };
      return distance(a) < distance(b);
    });
    // Only a bounded number of shapes is tried here; guided_pad falls back to the maze.
    if (lanes.size() > 16)
      lanes.resize(16);
    auto offer = [&](const std::vector<Goal> &head, std::vector<Goal> middle,
                     const std::vector<Goal> &tail) {
      auto path = head;
      path.insert(path.end(), middle.begin(), middle.end());
      path.insert(path.end(), tail.begin(), tail.end());
      double cost = 0;
      for (size_t i = 1; i < path.size(); ++i)
        cost += path[i - 1].layer == path[i].layer
                    ? std::hypot(double(path[i].point.x - path[i - 1].point.x),
                                 double(path[i].point.y - path[i - 1].point.y))
                    : double(options.via_cost_nm);
      proposals.push_back({std::move(path), cost});
    };
    for (const auto &head : starts)
      for (const auto &tail : ends) {
        const auto a = head.back(), b = tail.front();
        if (a.layer != b.layer)
          continue;
        offer(head, {}, tail);
        offer(head, {{{a.point.x, b.point.y}, a.layer}}, tail);
        offer(head, {{{b.point.x, a.point.y}, a.layer}}, tail);
        for (auto g : lanes) {
          if (g.via || g.layer != a.layer)
            continue;
          // The guide says where to run; the exact test decides whether a track of this
          // width really fits there.
          if (g.x1 == g.x2)
            offer(head,
                  {{{g.x1, a.point.y}, a.layer}, {{g.x1, b.point.y}, a.layer}},
                  tail);
          else
            offer(head,
                  {{{a.point.x, g.y1}, a.layer}, {{b.point.x, g.y1}, a.layer}},
                  tail);
        }
      }
    std::stable_sort(
        proposals.begin(), proposals.end(),
        [](const auto &a, const auto &b) { return a.cost < b.cost; });
    for (const auto &p : proposals) {
      ++guide_patterns;
      budget();
      if (commit(p.path, net))
        return true;
    }
    return false;
  }
  bool guided_pad(uint32_t pad) {
    budget();
    const auto d = candidate.db->design;
    auto net = static_cast<uint32_t>(d->pads()->Get(pad)->net());
    if (state->connected[pad])
      return true;
    state->attempted[pad] = 1;
    // Per-branch backbone outside the bookkeeping: the pad's own branch width, no tapping on a branch-only layer,
    // and the tapped object itself wide enough for the branch (branch_tap; no accumulated sums here).
    BranchScope branch_scope(*this, has_branches(net) ? int32_t(net) : -1, pad);
    const auto allowed = d->nets()->Get(net)->allowed_layers() & signal_layers;
    const auto source_layers = d->pads()->Get(pad)->copper_layers() & allowed;
    auto source = candidate.pad(pad);
    auto targets = goals(net, source, allowed);
    std::fill(blockers.begin(), blockers.end(), 0);
    if (!source_layers || targets.empty()) {
      ++access_failures;
      failure(pad, "no-permitted-terminal-layer");
      return false;
    }
    if (guided_patterns(pad, targets, allowed)) {
      state->connected[pad] = 1;
      return true;
    }
    // Each connection gets a bounded slice of the expansion budget, so that a guided pass
    // with a small budget (a probe) reaches every pad and reports how many it could connect,
    // instead of spending everything on the first blocked one. A connection that runs out of
    // its slice is reported as a failure of that connection.
    uint64_t divisor = std::max<size_t>(1, state->connected.size());
    uint64_t slice_cap = 20'000, budget = options.expansion_budget;
    if (options.search_flags & PCBDC_SEARCH_PENDING_SLICE) {
      // Share the remaining budget among connections still open, so the last
      // blocked terminals can search further than 1 cm^2 instead of the same
      // slice the first (easy) connections used. Without the flag the whole
      // budget is divided by all pads.
      uint64_t pending = 0;
      for (uint32_t p = 0; p < state->connected.size(); ++p)
        pending += (d->pads()->Get(p)->net() >= 0 && !state->connected[p]) ? 1 : 0;
      divisor = std::max<uint64_t>(1, pending);
      slice_cap = 100'000;
      budget -= std::min(options.expansion_budget, state->expansions);
    }
    const auto slice = std::clamp<uint64_t>(budget / divisor, 128, slice_cap);
    for (int64_t halo : {400'000, 1'200'000, 3'000'000, -1}) {
      ++guide_searches;
      if (halo != 400'000)
        ++guide_widenings;
      if (maze(source, source_layers, targets, allowed,
               static_cast<int32_t>(net), pad, halo, slice)) {
        state->connected[pad] = 1;
        return true;
      }
    }
    if (options.grid_nm > 25'000) {
      const auto old_grid = options.grid_nm;
      options.grid_nm = std::max<int64_t>(25'000, old_grid / 2);
      // The pad's escape choices are generated again on the finer grid: choices made
      // for another pitch do not lie on this grid.
      auto saved = std::move(accesses[pad]);
      accesses[pad].clear();
      ++refined_searches;
      bool ok = false;
      try {
        ok = maze(source, source_layers, targets, allowed,
                  static_cast<int32_t>(net), pad, 1'200'000, slice);
      } catch (...) {
        options.grid_nm = old_grid;
        accesses[pad] = std::move(saved);
        throw;
      }
      options.grid_nm = old_grid;
      accesses[pad] = std::move(saved);
      if (ok) {
        state->connected[pad] = 1;
        return true;
      }
    }
    if (accesses[pad].empty() &&
        d->pads()->Get(pad)->kind() == ir::PadType::Smd) {
      ++access_failures;
      failure(pad, "sampled-package-access-exhausted");
    } else {
      ++corridor_failures;
      failure(pad, "corridor-or-connection-work-limit");
    }
    return false;
  }
  // ---- Planes ----
  // Lays the plane taps of the global plan: for each pad of a plane net that does not sit on
  // its plane's layer, an L-shaped track and a via at the planned site, or else at the end of
  // one of the pad's escape choices.
  void realize_planes() {
    Measure timing{plane_s};
    const auto d = candidate.db->design;
    for (auto t : plane_taps(candidate)) {
      budget();
      if (tapped[t.pad])
        continue;
      std::fill(blockers.begin(), blockers.end(), 0);
      state->attempted[t.pad] = 1;
      if (t.direct) {
        tapped[t.pad] = 1;
        ++realized_taps;
        continue;
      }
      const auto allowed =
          d->nets()->Get(t.net)->allowed_layers() & signal_layers;
      const auto source = candidate.pad(t.pad);
      const auto plane_layer = d->planes()->Get(t.plane)->layer();
      bool ok = false;
      std::vector<pcbdc_point> locations;
      if (t.planned)
        locations.push_back({t.x, t.y});
      // Where the planned tap does not fit, try the pad's local escape choices instead.
      for (const auto &a : accesses[t.pad])
        locations.push_back(a.path.back().point);
      auto plane = d->planes()->Get(t.plane);
      auto outer = geo::loop(plane->outline());
      std::vector<std::vector<geo::Point>> holes;
      for (auto h : *plane->holes())
        holes.push_back(geo::loop(h));
      for (auto at : locations) {
        if (!geo::polygon_inside(geo::point(at), outer))
          continue;
        bool hole = false;
        for (const auto &h : holes)
          hole |= geo::polygon_inside(geo::point(at), h);
        if (hole)
          continue;
        for (uint32_t l = 0; l < d->layers()->size() && !ok; ++l)
          if ((allowed & d->pads()->Get(t.pad)->copper_layers()) &
              (uint32_t(1) << l))
            for (auto corner :
                 {pcbdc_point{source.x, at.y}, pcbdc_point{at.x, source.y}})
              if (commit({{source, l}, {corner, l}, {at, l}, {at, plane_layer}},
                         static_cast<int32_t>(t.net))) {
                ok = true;
                break;
              }
        if (ok)
          break;
      }
      if (ok) {
        tapped[t.pad] = 1;
        ++realized_taps;
      } else {
        ++tap_failures;
        failure(t.pad, "plane-tap-exact-access-failed");
      }
    }
  }
  // ---- Reporting ----
  // detail_report() writes the JSON of this evaluation into state->detail_report: counters of
  // each phase, failures per pad, repair transactions, allocation rejections.
  void detail_report() {
    std::ostringstream out;
    out << "{\"guided\":" << (guided ? "true" : "false") << ",\"guide_key\":\""
        << state->guide_key
        << "\",\"guide_pattern_attempts\":" << guide_patterns
        << ",\"guide_searches\":" << guide_searches
        << ",\"guide_widenings\":" << guide_widenings
        << ",\"refined_searches\":" << refined_searches
        << ",\"access_failures\":" << access_failures
        << ",\"corridor_failures\":" << corridor_failures
        << ",\"plane_taps_realized\":"
        << std::count(tapped.begin(), tapped.end(), uint8_t(1))
        << ",\"allocated_branches_realized\":" << allocations_realized
        << ",\"allocated_branches_reused\":" << allocations_reused
        << ",\"allocated_branches_failed\":" << allocations_failed
        << ",\"branch_only_refusals\":" << branch_only_refusals
        << ",\"trunk_branches\":{\"preferred\":" << trunk_wide << ",\"middle\":" << trunk_mid
        << ",\"minimum\":" << trunk_narrow << '}'
        << ",\"allocation_rejections\":[";
    for (size_t i = 0; i < allocation_rejections.size(); ++i)
      out << (i ? "," : "") << allocation_rejections[i];
    out << ']'
        << ",\"plane_tap_realization_events\":" << realized_taps
        << ",\"plane_tap_failures\":" << tap_failures
        << ",\"plane_fill_verified\":false,\"nested_timing_s\":{\"guide_"
           "patterns\":"
        << guide_patterns_s << ",\"maze\":" << maze_s
        << ",\"plane_access\":" << plane_s << ",\"coupled_repair\":" << repair_s
        << '}'
        << ",\"construction_policy\":{\"lane_samples_per_connection\":16,"
           "\"guide_halo_nm\":[400000,1200000,3000000],\"unrestricted_"
           "fallback\":true,\"refine_min_grid_nm\":25000,\"max_coupled_"
           "transactions\":"
        << repair_cap();
    // Fields of optional settings appear only when the setting is used, so the report of a
    // default run (and the routing-state digest computed from it) does not change.
    if (options.search_flags)
      out << ",\"search_flags\":" << options.search_flags;
    if (options.repair_trials || options.repair_nets || options.net_order ||
        options.repair_mode)
      out << ",\"max_coupled_nets\":" << repair_net_cap()
          << ",\"repair_mode\":\""
          << (options.repair_mode == PCBDC_REPAIR_NEGOTIATED ? "negotiated"
              : options.repair_mode == PCBDC_REPAIR_REGIONAL ? "regional"
                                                          : "blockers")
          << "\",\"net_order\":\""
          << (options.net_order == PCBDC_NET_ORDER_DENSITY ? "density"
              : options.net_order == PCBDC_NET_ORDER_SHORT ? "short"
                                                        : "hash")
          << '"';
    out << '}'
        << ",\"coupled_repair_trials\":" << repair_trials
        << ",\"coupled_repair_commits\":" << repair_commits
        << ",\"coupled_repair_duplicate_skips\":" << repair_duplicate_skips;
    if (options.repair_mode == PCBDC_REPAIR_NEGOTIATED)
      out << ",\"negotiated_setbacks\":" << negotiated_setbacks
          << ",\"best_state_restores\":" << best_restores;
    out
        << ",\"coupled_repair_transactions\":[";
    for (size_t i = 0; i < repair_transactions.size(); ++i) {
      if (i)
        out << ',';
      out << repair_transactions[i];
    }
    out << ']'
        << ",\"checked_contract_rejections\":" << checked_contract_rejections
        << ",\"checked_repair_contract\":";
    if (candidate.repair_contract)
      out << "{\"digest\":\"" << candidate.repair_contract->digest
          << "\",\"groups\":" << candidate.repair_contract->groups.size()
          << ",\"protected_plane_objects\":"
          << candidate.repair_contract->plane_copper.size()
          << ",\"zone_fill_verified\":false}";
    else
      out << "null";
    out << ",\"failures\":[";
    for (size_t i = 0; i < detail_failures.size(); ++i) {
      if (i)
        out << ',';
      out << detail_failures[i];
    }
    out << "],\"access_proposal_context\":\"" << access_context
        << "\",\"access_proposals\":[";
    bool first = true;
    for (uint32_t pad = 0; pad < accesses.size(); ++pad) {
      if (accesses[pad].empty())
        continue;
      if (!first)
        out << ',';
      first = false;
      out << "{\"pad\":" << pad << ",\"alternatives\":" << accesses[pad].size()
          << ",\"preferred\":[";
      bool first_point = true;
      for (auto p : accesses[pad].front().path) {
        if (!first_point)
          out << ',';
        first_point = false;
        out << "{\"x\":" << p.point.x << ",\"y\":" << p.point.y
            << ",\"layer\":" << p.layer << '}';
      }
      out << "]}";
    }
    out << "],\"access_proposal_scope\":\"Last package-local proposals in the "
           "recorded copper context; revalidated before every commit. Not "
           "committed copper.\"}";
    state->detail_report = out.str();
  }
  // ---- Coupled repair ----
  // After a guided pass, pads may stay open because other nets are in the way. coupled_repair()
  // runs transactions: remove the copper of a small set of nets around an open pad, route the
  // open net first and then the removed nets again, and keep the result only if it is better
  // and breaks nothing that must hold; otherwise restore the state. The repair mode decides how
  // the set is chosen (recorded blockers, or nets in a window: regional_candidates) and what
  // must hold. finish() ends any evaluation with the audit; run_links() is the entry point of
  // pcbdc_repair_links.
  size_t repair_net_cap() const {
    return options.repair_nets ? options.repair_nets
           : options.repair_mode != PCBDC_REPAIR_BLOCKERS ? 8
                                                       : 4;
  }
  // Regional rip-up targets: for each unresolved signal pad, the window spans
  // the pad and the nearest pad already in its net's root component (+1 mm,
  // at most 12 mm per side). Nets with copper in the window rank by object
  // count there. Plane nets are never ripped.
  std::vector<std::pair<uint32_t, std::vector<uint32_t>>>
  regional_candidates(const Connectivity &graph) const {
    std::vector<std::pair<uint32_t, std::vector<uint32_t>>> out;
    const auto d = candidate.db->design;
    const int64_t margin = 1'000'000, limit = 12'000'000;
    // A net with a group in the checked contract (for example a power net routed and
    // checked in an earlier stage) cannot be re-routed without breaking the contract, so it
    // is never put in a rip set.
    std::vector<uint8_t> contracted(d->nets()->size());
    if (candidate.repair_contract)
      for (const auto &group : candidate.repair_contract->groups)
        if (group.size() > 1)
          contracted[uint32_t(d->pads()->Get(group.front())->net())] = 1;
    for (uint32_t n = 0; n < d->nets()->size(); ++n) {
      const auto first = candidate.db->net_offsets[n],
                 end = candidate.db->net_offsets[n + 1];
      if (end - first < 2 || plane_nets[n] || contracted[n] ||
          !(d->nets()->Get(n)->allowed_layers() & signal_layers))
        continue;
      const auto root = candidate.db->net_pads[first];
      for (auto p = first + 1; p < end; ++p) {
        const auto pad = candidate.db->net_pads[p];
        if (graph.components[pad] == graph.components[root])
          continue;
        const auto at = candidate.pad(pad);
        pcbdc_point near = candidate.pad(root);
        double best = 1e300;
        for (auto q = first; q < end; ++q) {
          const auto other = candidate.db->net_pads[q];
          if (graph.components[other] != graph.components[root])
            continue;
          const auto o = candidate.pad(other);
          const double dist = std::hypot(double(o.x - at.x), double(o.y - at.y));
          if (dist < best)
            best = dist, near = o;
        }
        const auto clamp_to = [&](int64_t v, int64_t c) {
          return std::clamp(v, c - limit, c + limit);
        };
        const int64_t x1 = clamp_to(std::min(at.x, near.x) - margin, at.x),
                      x2 = clamp_to(std::max(at.x, near.x) + margin, at.x),
                      y1 = clamp_to(std::min(at.y, near.y) - margin, at.y),
                      y2 = clamp_to(std::max(at.y, near.y) + margin, at.y);
        std::map<uint32_t, uint32_t> count;
        for (const auto &c : state->copper) {
          if (c.net < 0 || uint32_t(c.net) == n || plane_nets[uint32_t(c.net)] ||
              contracted[uint32_t(c.net)])
            continue;
          const auto h = c.width_nm / 2;
          if (std::max(c.x1, c.x2) + h < x1 || std::min(c.x1, c.x2) - h > x2 ||
              std::max(c.y1, c.y2) + h < y1 || std::min(c.y1, c.y2) - h > y2)
            continue;
          ++count[uint32_t(c.net)];
        }
        std::vector<std::pair<double, uint32_t>> ranked;
        for (auto [net, k] : count)
          ranked.push_back({k / (1.0 + 2.0 * (net < rip_history.size()
                                                  ? rip_history[net]
                                                  : 0)),
                            net});
        std::sort(ranked.rbegin(), ranked.rend());
        std::vector<uint32_t> nets;
        for (auto [k, net] : ranked)
          nets.push_back(net);
        out.push_back({pad, std::move(nets)});
      }
    }
    return out;
  }
  std::vector<uint32_t> rip_history;
  struct BestState {
    RouteState state;
    std::vector<uint8_t> tapped;
    uint32_t unresolved;
  };
  std::optional<BestState> best_state;
  uint64_t negotiated_setbacks = 0, best_restores = 0;
  uint64_t repair_cap() const {
    return options.repair_trials ? options.repair_trials : 3;
  }
  // Ordering score for nets of equal declared priority (higher routes first).
  // DENSITY: foreign pads per mm^2 inside the net's pad box (+0.5 mm halo), a
  // measure of local crowding; SHORT: negative half-perimeter. Both are heuristics;
  // the default order is the seeded hash.
  std::vector<double> net_order_scores() const {
    const auto d = candidate.db->design;
    const auto nets = d->nets()->size();
    std::vector<double> score(nets, 0);
    std::vector<std::array<int64_t, 4>> box(
        nets, {INT64_MAX, INT64_MAX, INT64_MIN, INT64_MIN});
    for (uint32_t n = 0; n < nets; ++n)
      for (auto p = candidate.db->net_offsets[n];
           p < candidate.db->net_offsets[n + 1]; ++p) {
        const auto at = candidate.pad(candidate.db->net_pads[p]);
        auto &b = box[n];
        b = {std::min(b[0], int64_t(at.x)), std::min(b[1], int64_t(at.y)),
             std::max(b[2], int64_t(at.x)), std::max(b[3], int64_t(at.y))};
      }
    const int64_t halo = 500'000;
    for (uint32_t n = 0; n < nets; ++n) {
      const auto &b = box[n];
      if (b[0] > b[2])
        continue;
      const double w = double(b[2] - b[0] + 2 * halo) / 1e6,
                   h = double(b[3] - b[1] + 2 * halo) / 1e6;
      if (options.net_order == PCBDC_NET_ORDER_SHORT) {
        score[n] = -(w + h);
        continue;
      }
      uint32_t foreign = 0;
      for (uint32_t p = 0; p < d->pads()->size(); ++p) {
        if (d->pads()->Get(p)->net() == int32_t(n))
          continue;
        const auto at = candidate.pad(p);
        foreign += at.x >= b[0] - halo && at.x <= b[2] + halo &&
                   at.y >= b[1] - halo && at.y <= b[3] + halo;
      }
      score[n] = foreign / (w * h);
    }
    return score;
  }
  void coupled_repair() {
    Measure timing{repair_s};
    // Failures recorded inside a transaction that may be rolled back are not reported;
    // failures of ordinary routing afterwards are, and can become new repair targets.
    // repair_active marks the transaction; the trial count is only a budget.
    struct Scope {
      bool &active;
      ~Scope() { active = false; }
    } scope{repair_active};
    repair_active = true;
    auto before = audit_connectivity(candidate, *state, false, cancel);
    const bool negotiated = options.repair_mode == PCBDC_REPAIR_NEGOTIATED;
    const bool regional = options.repair_mode != PCBDC_REPAIR_BLOCKERS;
    if (negotiated) {
      rip_history.resize(candidate.db->design->nets()->size());
      if (before->verified &&
          (!best_state || before->unresolved_pads < best_state->unresolved))
        best_state = BestState{*state, tapped, before->unresolved_pads};
    }
    const auto candidates =
        regional && before->verified ? regional_candidates(*before) : conflict_sets;
    Hash context_hash;
    physical_routing_hash(context_hash, state);
    auto context = context_hash.finish();
    for (const auto &[pad, blocking] : candidates) {
      if (repair_trials >= repair_cap())
        break;
      budget();
      const auto net = uint32_t(candidate.db->design->pads()->Get(pad)->net());
      std::vector<uint32_t> affected{net};
      for (auto n : blocking) {
        if (n != net)
          affected.push_back(n);
        if (affected.size() == repair_net_cap())
          break;
      }
      if (candidate.repair_contract) {
        const auto &contract = *candidate.repair_contract;
        auto protected_plane = [&](uint32_t n) {
          bool has_anchor = std::any_of(
              contract.plane_copper.begin(), contract.plane_copper.end(),
              [&](auto c) { return c.net == int32_t(n); });
          if (!has_anchor)
            return false;
          for (const auto &group : contract.groups)
            if (uint32_t(
                    candidate.db->design->pads()->Get(group.front())->net()) ==
                n)
              for (auto p : group)
                if (!before->verified ||
                    before->components[p] != before->components[group.front()])
                  return true;
          return false;
        };
        if (protected_plane(net)) {
          ++checked_contract_rejections;
          continue;
        }
        auto last =
            std::remove_if(affected.begin() + 1, affected.end(), [&](auto n) {
              if (!protected_plane(n))
                return false;
              ++checked_contract_rejections;
              return true;
            });
        affected.erase(last, affected.end());
      }
      if (affected.size() == 1)
        continue;
      // Different failure records can ask for the same set of nets. After a rollback
      // the copper is exactly as before, so trying the same set again would only use
      // up the repair budget.
      if (!repair_attempted.insert({context, affected}).second) {
        ++repair_duplicate_skips;
        continue;
      }
      ++repair_trials;
      auto record_trial = [&](const char *outcome, uint32_t after,
                              bool preserves) {
        std::ostringstream out;
        out << "{\"pad\":" << pad << ",\"affected_nets\":[";
        for (size_t i = 0; i < affected.size(); ++i) {
          if (i)
            out << ',';
          out << affected[i];
        }
        out << "],\"native_unresolved_before\":" << before->unresolved_pads
            << ",\"native_unresolved_after\":" << after
            << ",\"preserves_checked_groups\":"
            << (preserves ? "true" : "false") << ",\"outcome\":\""
            << outcome << "\"}";
        repair_transactions.push_back(out.str());
      };
      const auto saved = *state;
      const auto saved_taps = tapped;
      auto rollback = [&] {
        state->copper = saved.copper;
        state->index = saved.index;
        state->connected = saved.connected;
        state->attempted = saved.attempted;
        state->roots = saved.roots;
        tapped = saved_taps;
        goal_graph.reset();
      };
      state->copper.clear();
      goal_graph.reset();
      state->index = CopperGrid(*candidate.db);
      for (const auto &c : saved.copper)
        if (access_owned.contains(copper_key(c)) ||
            std::find(affected.begin(), affected.end(), uint32_t(c.net)) ==
                affected.end()) {
          state->index.insert(c, uint32_t(state->copper.size()));
          state->copper.push_back(c);
        }
      for (auto n : affected) {
        state->roots[n] = none;
        for (auto p = candidate.db->net_offsets[n];
             p < candidate.db->net_offsets[n + 1]; ++p) {
          auto id = candidate.db->net_pads[p];
          state->connected[id] = 0;
          state->attempted[id] = 0;
          tapped[id] = 0;
        }
      }
      try {
        // Escapes generated for the pads of the ripped nets are removed with them.
        joint_access();
        for (auto n : affected)
          if (!plane_nets[n]) {
            const auto first = candidate.db->net_offsets[n],
                       end = candidate.db->net_offsets[n + 1];
            if (first == end)
              continue;
            const auto root = candidate.db->net_pads[first];
            state->roots[n] = root;
            state->connected[root] = state->attempted[root] = 1;
            for (auto p = first; p < end; ++p)
              guided_pad(candidate.db->net_pads[p]);
          }
        realize_planes();
        auto after = audit_connectivity(candidate, *state, false, cancel);
        std::vector<uint32_t> partition(state->connected.size(), none);
        for (uint32_t g = 0; g < after->groups.size(); ++g)
          for (auto p : after->groups[g].second)
            partition[p] = g;
        bool preserves = before->verified && after->verified;
        // Regional transactions may re-route copper laid by this evaluation; the checked
        // contract below still protects every group checked earlier.
        if (!regional)
        for (const auto &[n, pads] : before->groups) {
          (void)n;
          for (auto p : pads)
            if (partition[p] != partition[pads.front()])
              preserves = false;
        }
        if (candidate.repair_contract &&
            !repair_contract_preserved(candidate, *candidate.repair_contract,
                                       *state, *after)) {
          preserves = false;
          ++checked_contract_rejections;
        }
        const auto target_root =
            candidate.db->net_pads[candidate.db->net_offsets[net]];
        const bool target_connected =
            after->verified &&
            after->components[pad] == after->components[target_root];
        const bool setback =
            negotiated && preserves && target_connected &&
            after->unresolved_pads >= before->unresolved_pads &&
            after->unresolved_pads <= before->unresolved_pads + 2;
        if (preserves &&
            (after->unresolved_pads < before->unresolved_pads || setback)) {
          if (negotiated) {
            negotiated_setbacks += setback;
            // History: ripped nets left broken become costlier to rip again.
            for (size_t i = 1; i < affected.size(); ++i) {
              const auto n = affected[i];
              const auto f = candidate.db->net_offsets[n],
                         e = candidate.db->net_offsets[n + 1];
              for (auto q = f; q < e; ++q)
                if (after->components[candidate.db->net_pads[q]] !=
                    after->components[candidate.db->net_pads[f]]) {
                  ++rip_history[n];
                  break;
                }
            }
            if (after->unresolved_pads < best_state->unresolved)
              best_state = BestState{*state, tapped, after->unresolved_pads};
          }
          record_trial(setback ? "negotiated-setback" : "committed",
                       after->unresolved_pads, preserves);
          ++repair_commits;
          before = std::move(after);
          physical_routing_hash(context_hash = Hash{}, state);
          context = context_hash.finish();
        } else {
          record_trial("rolled-back", after->unresolved_pads, preserves);
          rollback();
        }
      } catch (...) {
        record_trial("interrupted-and-rolled-back", before->unresolved_pads,
                     false);
        rollback();
        throw;
      }
    }
    if (negotiated && best_state && before->verified &&
        before->unresolved_pads > best_state->unresolved) {
      ++best_restores;
      const auto &best = best_state->state;
      state->copper = best.copper;
      state->index = best.index;
      state->connected = best.connected;
      state->attempted = best.attempted;
      state->roots = best.roots;
      tapped = best_state->tapped;
      goal_graph.reset();
    }
  }
  std::shared_ptr<RouteState> finish() {
    state->plane_access = tapped;
    state->connectivity = audit_connectivity(
        candidate, *state, (flags & PCBDC_ROUTE_NO_CACHE) != 0, cancel);
    state->elapsed_s =
        std::chrono::duration<double>(std::chrono::steady_clock::now() - start)
            .count();
    state->workspace_bytes =
        workspace.slots.capacity() * sizeof(Workspace::Slot) +
        workspace.labels.capacity() * sizeof(SearchLabel) +
        workspace.heap.capacity() * sizeof(HeapItem);
    detail_report();
    return state;
  }
  std::shared_ptr<RouteState> run_links(const uint32_t *pairs, size_t count) {
    require(candidate.routing &&
                candidate.routing->pose_digest == candidate.pose_digest() &&
                candidate.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT,
            "Feedback requires current exact copper");
    state->copper = candidate.routing->copper;
    state->index = candidate.routing->index;
    state->connected = candidate.routing->connected;
    state->attempted = candidate.routing->attempted;
    state->roots = candidate.routing->roots;
    state->plane_access = candidate.routing->plane_access;
    tapped = state->plane_access;
    state->inherited = state->copper.size();
    state->invalidated = 0;
    state->reuse_reason = "checked-partition-repair-request";
    state->flags |= PCBDC_ROUTE_RETAINED_SEED;
    Hash key;
    key.integer(state->flags);
    key.add(state->evaluation_key.data(), state->evaluation_key.size());
    for (size_t i = 0; i < 2 * count; ++i)
      key.integer(pairs[i], 4);
    const auto physical = candidate.digest();
    key.add(physical.data(), physical.size());
    state->evaluation_key = key.finish();
    state->termination = "completed-feedback-pass";
    try {
      joint_access();
      for (size_t i = 0; i < count; ++i) {
        budget();
        auto a = pairs[2 * i], b = pairs[2 * i + 1];
        const auto d = candidate.db->design;
        auto net = uint32_t(d->pads()->Get(a)->net());
        auto allowed = d->nets()->Get(net)->allowed_layers() & signal_layers;
        auto source_layers = d->pads()->Get(a)->copper_layers() & allowed;
        const auto root = state->roots[net];
        state->roots[net] = b;
        bool ok = false;
        try {
          // The request names two pads, but what must be joined are the copper groups
          // they belong to. Targets are all copper of the destination group as audited,
          // escape vias included; the source's own unconnected copper is not a target.
          const auto targets = goals(net, candidate.pad(a), allowed, true);
          std::fill(blockers.begin(), blockers.end(), 0);
          ok = (guided ? guided_patterns(a, targets, allowed)
                       : patterns(candidate.pad(a), source_layers, targets,
                                  int32_t(net))) ||
               maze(candidate.pad(a), source_layers, targets, allowed,
                    int32_t(net), a, -1,
                    std::max<uint64_t>(128, options.expansion_budget / count));
        } catch (...) {
          state->roots[net] = root;
          throw;
        }
        state->roots[net] = root;
        state->attempted[a] = state->attempted[b] = 1;
        if (!ok)
          failure(a, "checked-partition-bridge-failed");
      }
    } catch (const Stop &) {
      if (state->termination == "completed-feedback-pass")
        state->termination = "label-memory-budget";
    }
    return finish();
  }
  // ---- Allocations ----
  // Laying the exact allocations of a global plan before any search. realize_allocations()
  // takes them in the planner's order, tests each whole path, lays it (commit_allocation) or
  // records why not; pads of refused paths are connected later by guided_pad.
  //
  // A planned connection of a power net: laid at the trunk width outside the points flagged
  // as neck and at the net's minimum width at them.
  uint32_t trunk_wide = 0, trunk_mid = 0, trunk_narrow = 0;
  bool commit_trunk(const ExactAllocation &al, int64_t trunk) {
    const auto net = int32_t(al.net);
    const auto &p = al.path;
    if (al.narrow.size() != p.size())
      return false;
    const auto minimum = candidate.db->design->nets()->Get(al.net)->width_nm();
    if (width_override.empty())
      width_override.assign(candidate.db->design->nets()->size(), 0);
    const auto saved_neck = neck_net;
    const auto saved_width = width_override[al.net];
    neck_net = -1;
    const auto size = state->copper.size();
    const auto index = state->index;
    bool ok = true;
    auto restore = [&] {
      width_override[al.net] = saved_width;
      neck_net = saved_neck;
    };
    try {
      for (size_t i = 1; ok && i < p.size();) {
        const auto a = p[i - 1];
        if (a.layer != p[i].layer) {
          require(a.point.x == p[i].point.x && a.point.y == p[i].point.y,
                  "Layer transition changes position");
          ok = via(a.point, net);
          if (ok)
            add(a.point, p[i].point, p[i].layer, net, true);
          ++i;
          continue;
        }
        const bool thin = al.narrow[i - 1] || al.narrow[i];
        size_t j = i;
        while (j + 1 < p.size() && p[j + 1].layer == a.layer &&
               bool(al.narrow[j] || al.narrow[j + 1]) == thin) {
          const auto ux = p[j].point.x - a.point.x, uy = p[j].point.y - a.point.y,
                     vx = p[j + 1].point.x - p[j].point.x, vy = p[j + 1].point.y - p[j].point.y;
          if (ux * vy - uy * vx != 0 || ux * vx + uy * vy < 0)
            break;
          ++j;
        }
        const auto b = p[j];
        if (a.point.x != b.point.x || a.point.y != b.point.y) {
          width_override[al.net] = thin ? minimum : trunk;
          ok = trace(a.point, b.point, a.layer, net);
          if (ok)
            add(a.point, b.point, a.layer, net);
        }
        i = j + 1;
      }
      if (ok)
        report_access_losses(net, size);
    } catch (...) {
      restore();
      state->copper.resize(size);
      state->index = index;
      throw;
    }
    restore();
    if (!ok) {
      state->copper.resize(size);
      state->index = index;
    }
    return ok;
  }
  bool commit_allocation(const ExactAllocation &al) {
    if (al.trunk_nm) {
      const auto minimum = candidate.db->design->nets()->Get(al.net)->width_nm();
      if (commit_trunk(al, al.trunk_nm))
        return ++trunk_wide, true;
      if (hard_trunk(al.net) && hard_floor_pct == 100)
        return false;
      // A fat pair trace is all or nothing: at a middle width it can be neither split nor called a pair.
      if (pair_fat(candidate.db->design->nets()->Get(al.net)->name()->str()))
        return ++trunk_narrow, commit(al.path, int32_t(al.net)); // hard widths: never laid at a middle or minimum width; the maze retries at trunk width
      if (commit_trunk(al, (al.trunk_nm + minimum) / 2))
        return ++trunk_mid, true;
      ++trunk_narrow;
    }
    return commit(al.path, int32_t(al.net));
  }
  void realize_allocations() {
    const auto &plans = exact_allocations(candidate);
    // Per-branch widths of planned power tasks (subtree sums; planned_branch_widths).
    std::map<uint32_t, double> branch_task_amps;
    const auto branch_tasks = planned_branch_widths(plans, &branch_task_amps);
    using Key = std::tuple<int64_t, int64_t, int64_t, int64_t, int64_t, int64_t,
                           int32_t, uint32_t>;
    auto key = [](pcbdc_copper c) {
      if (std::tie(c.x1, c.y1) > std::tie(c.x2, c.y2)) {
        std::swap(c.x1, c.x2);
        std::swap(c.y1, c.y2);
      }
      return Key{c.x1,       c.y1,       c.x2,  c.y2,
                 c.width_nm, c.drill_nm, c.net, c.layers};
    };
    std::set<Key> inherited;
    for (auto c : state->copper)
      inherited.insert(key(c));
    auto present = [&](const ExactAllocation &allocation) {
      const auto path = compact_path(allocation.path);
      auto rules = candidate.db->design->rules(); (void)rules;
      for (size_t j = 1; j < path.size(); ++j) {
        auto a = path[j - 1], b = path[j];
        bool via = a.layer != b.layer;
        pcbdc_copper c{
            a.point.x,
            a.point.y,
            b.point.x,
            b.point.y,
            via ? rules->via_diameter_nm()
                : candidate.db->design->nets()->Get(allocation.net)->width_nm(),
            via ? rules->via_drill_nm() : 0,
            int32_t(allocation.net),
            via ? full_layers : uint32_t(1) << a.layer};
        if (!inherited.contains(key(c)))
          return false;
      }
      return true;
    };
    for (size_t i = 0; i < plans.size();) {
      budget();
      size_t end = i + 1;
      while (end < plans.size() && plans[end].task == plans[i].task)
        ++end;
      bool reused = true;
      for (size_t j = i; j < end; ++j)
        reused = reused && present(plans[j]);
      if (reused) {
        allocations_reused += end - i;
        i = end;
        continue;
      }
      const auto size = state->copper.size();
      const auto index = state->index;
      bool ok = true;
      const bool explaining = explain_rejection;
      explain_rejection = true;
      rejection_kind = nullptr;
      rejection_object = none;
      // A planned task of a net with per-pin branch currents is laid at the width of the branches it carries; a
      // task that is not a leaf load branch (shared copper, a zero-current or entry pad) is refused on a branch-only
      // layer of its net (rule 4; trace refuses it too), so the pads beyond it are attached by the guided pass.
      const auto branch_task = branch_tasks.find(plans[i].task);
      BranchScope branch_scope(*this, branch_task != branch_tasks.end() ? int32_t(plans[i].net) : -1, none,
                               branch_task != branch_tasks.end() ? &branch_task->second.first : nullptr,
                               branch_task != branch_tasks.end() && branch_task->second.second == 0 ? 1 : 0,
                               branch_task_amps.contains(plans[i].task) ? branch_task_amps[plans[i].task] : -1.0);
      if (branch_task != branch_tasks.end() && (branch_task->second.second & (d_strict(plans[i].net) ? 3 : 1))) {
        const auto only = candidate.db->design->nets()->Get(plans[i].net)->branch_only_layers();
        for (size_t j = i; j < end && ok; ++j)
          for (const auto &point : plans[j].path)
            if (point.layer < 32 && ((only >> point.layer) & 1)) {
              ok = false;
              rejection_kind = "shared-branch-on-branch-only-layer";
              ++branch_only_refusals;
              break;
            }
      }
      try {
        for (size_t j = i; j < end && ok; ++j)
          ok = commit_allocation(plans[j]);
      } catch (...) {
        explain_rejection = explaining;
        state->copper.resize(size);
        state->index = index;
        goal_graph.reset();
        throw;
      }
      explain_rejection = explaining;
      if (!ok) {
        state->copper.resize(size);
        state->index = index;
        goal_graph.reset();
        allocations_failed += end - i;
        for (size_t j = i; j < end; ++j) {
          failure(plans[j].a, "allocated-task-exact-conflict");
          std::ostringstream why;
          why << "{\"net\":" << plans[j].net << ",\"pad\":" << plans[j].a << ",\"kind\":\""
              << (rejection_kind ? rejection_kind : "unknown") << "\",\"object\":";
          if (rejection_object == none) why << "null"; else why << rejection_object;
          if (rejection_kind && std::string(rejection_kind) == "copper" && rejection_object < state->copper.size())
            why << ",\"blocking_net\":" << state->copper[rejection_object].net;
          why << '}';
          allocation_rejections.push_back(why.str());
        }
      } else {
        allocations_realized += end - i;
        for (size_t j = i; j < end; ++j)
          if (plans[j].b == none)
            tapped[plans[j].a] = 1;
      }
      i = end;
    }
    if (plans.empty())
      return;
    goal_graph = audit_connectivity(candidate, *state, false, cancel);
    if (!goal_graph->verified)
      return;
    for (uint32_t n = 0; n < state->roots.size(); ++n) {
      const auto first = candidate.db->net_offsets[n],
                 end = candidate.db->net_offsets[n + 1];
      if (first == end)
        continue;
      const auto root = candidate.db->net_pads[first];
      state->roots[n] = root;
      for (auto p = first; p < end; ++p) {
        auto pad = candidate.db->net_pads[p];
        state->connected[pad] =
            goal_graph->components[pad] == goal_graph->components[root];
        state->attempted[pad] |= state->connected[pad];
      }
    }
  }
  // ---- run ----
  // One evaluation. Nets are ordered by declared priority, then by the optional score or the
  // seed. A guided pass first lays the plan's allocations, reserves pad escapes and lays plane
  // taps. Then every net is routed pad by pad: guided_pad in a guided pass, patterns then maze
  // otherwise, with special handling for pairs, restricted passes, trunk pours and per-branch
  // power nets. Coupled repair follows when requested. Always ends in finish(), also when a
  // budget ran out: the copper laid so far is the result.
  std::shared_ptr<RouteState> run() {
    std::vector<uint32_t> order(state->roots.size());
    std::iota(order.begin(), order.end(), 0);
    auto d = candidate.db->design;
    const auto order_score = options.net_order ? net_order_scores()
                                               : std::vector<double>{};
    std::stable_sort(order.begin(), order.end(), [&](auto a, auto b) {
      const auto ap = d->nets()->Get(a)->priority(),
                 bp = d->nets()->Get(b)->priority();
      if (ap != bp)
        return ap > bp;
      if (!order_score.empty() && order_score[a] != order_score[b])
        return order_score[a] > order_score[b];
      return options.seed ? Workspace::hash(
                                {static_cast<int32_t>(a),
                                 static_cast<int32_t>(options.seed),
                                 static_cast<uint32_t>(options.seed >> 32)}) <
                                Workspace::hash(
                                    {static_cast<int32_t>(b),
                                     static_cast<int32_t>(options.seed),
                                     static_cast<uint32_t>(options.seed >> 32)})
                          : a < b;
    });
    state->termination = "completed-bounded-pass";
    try {
      if (guided)
        realize_allocations();
      joint_access();
      if (guided)
        realize_planes();
      for (auto net : order) {
        budget();
        const auto first = candidate.db->net_offsets[net],
                   end = candidate.db->net_offsets[net + 1];
        if (first == end)
          continue;
        if ((flags & PCBDC_ROUTE_BACKBONE_ONLY) && !d->nets()->Get(net)->require_explicit_copper()) continue;
        if (guided && plane_nets[net])
          continue;
        if ((flags & PCBDC_ROUTE_PRIORITY_ONLY) && d->nets()->Get(net)->priority() == 0)
          continue;
        const auto allowed =
            d->nets()->Get(net)->allowed_layers() & signal_layers;
        if (!allowed)
          continue;
        // The second net of a pair waits until its partner's wide trace has been split (polish.hpp, step 1b).
        if (pair_deferred(d->nets()->Get(net)->name()->str()))
          continue;
        // Option ROUTE_ONLY: a pass restricted to the named nets (for example only the second nets of pairs).
        if (route_excluded(d->nets()->Get(net)->name()->str()))
          continue;
        // Net B of a split pair: its track lies unconnected. The pad nearest an end of that track that can reach it
        // becomes the root; every other pad then joins only copper connected to the root, so the pads beyond the
        // track's far end reach the root through the track instead of each side attaching to its own end of it.
        const bool bridge = pair_bridged(d->nets()->Get(net)->name()->str());
        if (bridge) {   // the net's root from an earlier pass (set before the net had copper) gives way to the pad that reaches the track
          // Copper of this net that no pad is connected to is the split track; its free ends are the targets. The
          // search starts from each pad and from each free end of copper that is connected to a pad (a cell's
          // authored exit stub), nearest first.
          goal_graph = audit_connectivity(candidate, *state, false, cancel);
          std::set<uint32_t> anchored;
          if (goal_graph->verified)
            for (auto j = first; j < end; ++j)
              anchored.insert(goal_graph->components[candidate.db->net_pads[j]]);
          std::map<std::tuple<uint32_t, int64_t, int64_t>, std::pair<int, uint32_t>> meeting;   // pieces ending here, component
          if (goal_graph->verified)
            for (size_t ci = 0; ci < state->copper.size(); ++ci) {
              const auto &c = state->copper[ci];
              if (c.net != static_cast<int32_t>(net) || c.drill_nm)
                continue;
              const auto component = goal_graph->components[d->pads()->size() + ci];
              for (auto key : {std::tuple<uint32_t, int64_t, int64_t>{c.layers, c.x1, c.y1}, std::tuple<uint32_t, int64_t, int64_t>{c.layers, c.x2, c.y2}}) {
                auto &entry = meeting[key];
                ++entry.first;
                entry.second = component;
              }
            }
          std::vector<Goal> ends;
          struct Start { pcbdc_point at; uint32_t layers; uint32_t pad; };
          std::vector<Start> starts;
          for (auto j = first; j < end; ++j) {
            const auto pad = candidate.db->net_pads[j];
            starts.push_back({candidate.pad(pad), d->pads()->Get(pad)->copper_layers() & allowed, pad});
          }
          for (const auto &[key, entry] : meeting) {
            if (entry.first != 1)
              continue;
            const pcbdc_point at{std::get<1>(key), std::get<2>(key)};
            if (!anchored.contains(entry.second)) {
              for (uint32_t l = 0; l < d->layers()->size(); ++l)
                if (std::get<0>(key) & allowed & (uint32_t(1) << l))
                  ends.push_back({at, l});
            } else {
              for (auto j = first; j < end; ++j)
                if (goal_graph->components[candidate.db->net_pads[j]] == entry.second) {
                  starts.push_back({at, std::get<0>(key) & allowed, candidate.db->net_pads[j]});
                  break;
                }
            }
          }
          auto reach = [&](pcbdc_point from) {
            double best = 1e30;
            for (const auto &e : ends)
              best = std::min(best, std::hypot(double(e.point.x - from.x), double(e.point.y - from.y)));
            return best;
          };
          if (int64_t ex, ey; net_exit(d->nets()->Get(net)->name()->str(), ex, ey)) {
            // The declared exit replaces every start on the cell's copper; pads elsewhere (the far end) stay.
            std::vector<Start> kept;
            uint32_t exit_pad = none;
            for (auto j = first; j < end; ++j)
              if (candidate.pad(candidate.db->net_pads[j]).x == ex && candidate.pad(candidate.db->net_pads[j]).y == ey)
                exit_pad = candidate.db->net_pads[j];
            if (exit_pad != none && goal_graph->verified) {
              for (const auto &s : starts)
                if (goal_graph->components[s.pad] != goal_graph->components[exit_pad])
                  kept.push_back(s);
              kept.push_back({pcbdc_point{ex, ey}, d->pads()->Get(exit_pad)->copper_layers() & allowed, exit_pad});
              starts = kept;
            }
          }
          std::stable_sort(starts.begin(), starts.end(), [&](const Start &a, const Start &b) { return reach(a.at) < reach(b.at); });
          for (const auto &start : ends.empty() ? std::vector<Start>{} : starts) {
            if (!start.layers)
              continue;
            auto nearest = ends;
            std::sort(nearest.begin(), nearest.end(), [&](const Goal &a, const Goal &b) {
              return std::hypot(double(a.point.x - start.at.x), double(a.point.y - start.at.y)) <
                     std::hypot(double(b.point.x - start.at.x), double(b.point.y - start.at.y));
            });
            if (patterns(start.at, start.layers, nearest, static_cast<int32_t>(net)) ||
                maze(start.at, start.layers, nearest, allowed, static_cast<int32_t>(net), start.pad)) {
              if (state->roots[net] != none && state->roots[net] != start.pad)
                state->connected[state->roots[net]] = 0;
              state->roots[net] = start.pad;
              state->connected[start.pad] = 1;
              state->attempted[start.pad] = 1;
              break;
            }
          }
          goal_graph.reset();
        }
        if (state->roots[net] == none) {
          auto root = candidate.db->net_pads[first];
          state->roots[net] = root;
          state->connected[root] = 1;
          state->attempted[root] = 1;
        }
        // A restricted pass (option ROUTE_ONLY) on a net that already has copper (a cell's authored breakout): the net is
        // rooted in the copper component that joins the most pads, those pads count as connected, and every other pad
        // attaches only to copper connected to that root. Otherwise the root would stay the net's first pad,
        // each cell pad would count as connected through the cell's own copper beside it, and nothing would
        // be searched from the cell to the rest of the net.
        bool rooted = false;
        if (!guided && !bridge) {
          const char *restricted = pcbdc::option("ROUTE_ONLY");
          if (restricted && *restricted &&
              std::any_of(state->copper.begin(), state->copper.end(), [&](const auto &c) { return c.net == static_cast<int32_t>(net); })) {
            goal_graph = audit_connectivity(candidate, *state, false, cancel);
            if (goal_graph->verified) {
              std::map<uint32_t, uint32_t> members;
              for (auto j = first; j < end; ++j)
                ++members[goal_graph->components[candidate.db->net_pads[j]]];
              uint32_t best = goal_graph->components[candidate.db->net_pads[first]];
              for (const auto &[component, count] : members)
                if (count > members[best])
                  best = component;
              if (members[best] > 1) {
                rooted = true;
                bool placed = false;
                for (auto j = first; j < end; ++j) {
                  const auto pad = candidate.db->net_pads[j];
                  const bool in = goal_graph->components[pad] == best;
                  state->connected[pad] = in;
                  if (in && !placed) {
                    state->roots[net] = pad;
                    state->attempted[pad] = 1;
                    placed = true;
                  }
                }
              }
            }
          }
        }
        const bool skeleton = flags & (PCBDC_ROUTE_PRIORITY_ONLY | PCBDC_ROUTE_BACKBONE_ONLY);
        // Explicit backbone into a trunk pour: the pour is the root; every pad
        // not already on the pour's layer inside it attaches to the pour or to
        // copper that reaches it.
        const bool pour_rooted = skeleton && !guided && !bridge && !rooted &&
                                 (flags & PCBDC_ROUTE_BACKBONE_ONLY) && trunk_nets[net];
        std::vector<pcbdc_point> pour_points;
        if (pour_rooted) {
          uint32_t pour_layers = 0;
          pour_points = trunk_landings(net, pour_layers);
          for (auto j = first; j < end; ++j) {
            const auto pad = candidate.db->net_pads[j];
            const auto at = candidate.pad(pad);
            bool on = false;
            for (auto plane : *d->planes())
              on |= plane->trunk() && plane->net() == net &&
                    (d->pads()->Get(pad)->copper_layers() & (uint32_t(1) << plane->layer())) &&
                    plane_interior(plane, {geo::Real(at.x), geo::Real(at.y)}, 0);
            state->connected[pad] = on;
            state->attempted[pad] = 1;
            if (on && pad < tapped.size())
              tapped[pad] = 1;
          }
          goal_graph.reset();
        }
        // Per-branch backbone (Net.branches): the net is rooted at its strongest entry (Net.branch_root), pads attach
        // heaviest branch first, each held to its own branch width (BranchScope) and only to copper that carries the
        // sum (branch_tap with the carried bookkeeping); other entries attach as heavy pads. Pads already joined to
        // the new root by earlier copper (declared links) count as connected; that copper is existing trunk.
        const bool branched = skeleton && !guided && !bridge && !rooted && !pour_rooted && has_branches(net);
        if (branched) {
          const auto want = d->nets()->Get(net)->branch_root();
          if (want >= 0 && uint32_t(want) != state->roots[net] && d->pads()->Get(uint32_t(want))->net() == int32_t(net) &&
              (d->pads()->Get(uint32_t(want))->copper_layers() & allowed)) {
            const auto old = state->roots[net];
            state->roots[net] = uint32_t(want);
            goal_graph = audit_connectivity(candidate, *state, false, cancel);
            if (goal_graph->verified)
              for (auto j = first; j < end; ++j) {
                const auto pad = candidate.db->net_pads[j];
                state->connected[pad] = goal_graph->components[pad] == goal_graph->components[uint32_t(want)];
              }
            else if (old != none)
              state->connected[old] = 0;
            state->connected[uint32_t(want)] = 1;
            state->attempted[uint32_t(want)] = 1;
            goal_graph.reset();
          }
        }
        branch_bookkeeping = branched;
        auto pour_distance = [&](uint32_t pad) {
          const auto at = candidate.pad(pad);
          double best = std::numeric_limits<double>::infinity();
          for (auto p : pour_points)
            best = std::min(best, std::hypot(double(p.x - at.x), double(p.y - at.y)));
          return best;
        };
        const auto preferred = d->nets()->Get(net)->preferred_width_nm();
        if (skeleton && width_override.empty())
          width_override.assign(d->nets()->size(), 0);
        // Width ladder, each pass only for connections still open: preferred;
        // preferred with 0.5 mm then 1.5 mm pad necks; the middle width with
        // 1 mm necks; then the declared minimum.
        const auto minimum = d->nets()->Get(net)->width_nm();
        for (int pass = skeleton && preferred > minimum ? 0 : 4; pass < 5; ++pass) {
        if (skeleton) {
          width_override[net] = pass < 3 ? preferred : pass == 3 ? (preferred + minimum) / 2 : 0;
          neck_net = pass >= 1 && pass <= 3 ? static_cast<int32_t>(net) : -1;
          neck_nm = pass == 1 ? 500'000 : pass == 2 ? 1'500'000 : 1'000'000;
        }
        // A priority-only pass grows each power tree outward from its root, nearest pads
        // first, instead of in pad-index order, to keep trunks short.
        std::vector<uint32_t> pad_order(candidate.db->net_pads.begin() + first,
                                        candidate.db->net_pads.begin() + end);
        if (pour_rooted)
          std::stable_sort(pad_order.begin(), pad_order.end(), [&](uint32_t a, uint32_t b) {
            return pour_distance(a) < pour_distance(b);
          });
        else if (skeleton) {
          const auto root_at = candidate.pad(state->roots[net]);
          std::stable_sort(pad_order.begin(), pad_order.end(), [&](uint32_t a, uint32_t b) {
            const auto pa = candidate.pad(a), pb = candidate.pad(b);
            return std::hypot(double(pa.x - root_at.x), double(pa.y - root_at.y)) <
                   std::hypot(double(pb.x - root_at.x), double(pb.y - root_at.y));
          });
          if (branched)   // heaviest branch first; equal currents (unbudgeted pads: 0 A) nearest first
            std::stable_sort(pad_order.begin(), pad_order.end(), [&](uint32_t a, uint32_t b) {
              return branch_peak(net, a) > branch_peak(net, b);
            });
        }
        for (const auto pad : pad_order) {
          if (state->connected[pad])
            continue;
          if (guided) {
            guided_pad(pad);
            continue;
          }
          BranchScope branch_scope(*this, branched ? int32_t(net) : -1, pad);
          const auto copper_before = state->copper.size();
          budget();
          state->attempted[pad] = 1;
          const auto source_layers =
              d->pads()->Get(pad)->copper_layers() & allowed;
          if (!source_layers)
            continue;
          auto source = candidate.pad(pad);
          // In such a pass a pad attaches only to copper that reaches the net's root; a
          // pad's own reserved escape is not a connection to the tree.
          auto targets = pour_rooted ? trunk_goals(net, source, allowed)
                                     : goals(net, source, allowed, skeleton || bridge || rooted);
          if (int64_t ex, ey; rooted && net_exit(d->nets()->Get(net)->name()->str(), ex, ey)) {
            targets.clear();
            for (uint32_t l = 0; l < d->layers()->size(); ++l)
              if (d->pads()->Get(state->roots[net])->copper_layers() & allowed & (uint32_t(1) << l))
                targets.push_back({pcbdc_point{ex, ey}, l});
          }
          if (targets.empty())
            continue;
          if (patterns(source, source_layers, targets,
                       static_cast<int32_t>(net)) ||
              maze(source, source_layers, targets, allowed,
                   static_cast<int32_t>(net), pad, -1,
                   // Bounded per connection so one blocked power branch cannot
                   // use up the label workspace of the whole pass.
                   // The final minimum-width pass may search a wider area.
                   skeleton ? (pass == 4 ? 200'000 : 30'000) : UINT64_MAX)) {
            state->connected[pad] = 1;
            if (branched)
              branch_charge(net, pad, copper_before, targets);
            // Reached a pour landing or copper joined to one: the pad now has plane
            // access, so a later guided pass plans no second tap for it.
            if (pour_rooted && pad < tapped.size())
              tapped[pad] = 1;
            if (skeleton || bridge || rooted)
              goal_graph.reset();
          }
          // Option ROUTE_TRACE: one line per attempted connection of a restricted pass (source pad, nearest target, outcome).
          if (pcbdc::option("ROUTE_TRACE") && pcbdc::option("ROUTE_ONLY") && *pcbdc::option("ROUTE_ONLY"))
            std::fprintf(stderr, "route-trace net=%s pad=%u at=(%.2f,%.2f) layers=%x targets=%zu nearest=(%.2f,%.2f,L%u) connected=%d maze=%s expansions=%llu\n",
                         d->nets()->Get(net)->name()->c_str(), pad, source.x / 1e6, source.y / 1e6, source_layers, targets.size(),
                         targets[0].point.x / 1e6, targets[0].point.y / 1e6, targets[0].layer, int(state->connected[pad]), maze_outcome,
                         static_cast<unsigned long long>(state->expansions));
        }
        }
        if (rooted)
          goal_graph.reset();
        if (skeleton) {
          width_override[net] = 0;
          neck_net = -1;
        }
        branch_bookkeeping = false;
        if (guided && (flags & PCBDC_ROUTE_REPAIR) &&
            options.repair_mode == PCBDC_REPAIR_BLOCKERS &&
            repair_trials < repair_cap() &&
            !conflict_sets.empty())
          coupled_repair();
      }
      if (guided && (flags & PCBDC_ROUTE_REPAIR)) {
        // Regional mode re-collects windows after each pass that committed.
        for (int pass = 0; pass < (options.repair_mode ? 4 : 1); ++pass) {
          const auto commits = repair_commits;
          coupled_repair();
          if (repair_commits == commits || repair_trials >= repair_cap())
            break;
        }
      }
    } catch (const Stop &) {
      if (state->termination == "completed-bounded-pass")
        state->termination = "label-memory-budget";
    }
    return finish();
  }
};
// ---- Part 7: the router's tests for the planners ----
// ExactPlanGeometry implements PlanGeometry (engine.hpp) with a private Evaluator, so a planner
// tests its proposals with exactly the rules the router will apply. It works on its own copy
// of the copper and never changes the candidate, also when it runs out of time.
struct ExactPlanGeometry final : PlanGeometry {
  Evaluator evaluator;
  bool retained_access = false;
  struct RejectedSample {
    pcbdc_copper sample;
    uint32_t attempts = 0;
  };
  std::map<std::pair<std::string, uint32_t>, RejectedSample> rejected_samples;
  std::map<std::pair<uint32_t, uint32_t>, std::vector<std::vector<RoutePoint>>>
      cache;
  static Candidate oracle_source(const Candidate &c) {
    auto result = c;
    result.repair_contract.reset();
    result.global_plan.reset();
    return result;
  }
  ExactPlanGeometry(const Candidate &c, double seconds, int64_t grid,
                    bool retain_copper)
      : evaluator(oracle_source(c),
                  pcbdc_route_options{100'000'000, 1'000'000'000, seconds, grid, 0,
                                   2'000'000, 0, 0, 0, 0, 0, 0},
                  PCBDC_ROUTE_FRESH), retained_access(retain_copper) {
    if (retain_copper) {
      (void)planning_seed(c);
      evaluator.state->copper = c.routing->copper;
      evaluator.state->index = c.routing->index;
    }
  }
  std::vector<pcbdc_copper> base_copper;
  std::optional<CopperGrid> base_index;
  std::vector<uint32_t> occupancy_seen;
  uint32_t occupancy_generation = 0;
  std::map<CopperKey, uint32_t> overlay_objects;
  void overlay(const std::vector<pcbdc_copper> &extra) override {
    auto &e = evaluator;
    has_overlay = !extra.empty();
    if (!base_index) {
      base_copper = e.state->copper;
      base_index = e.state->index;
    }
    // The copper index is kept and only the changed pieces are updated. Pieces no longer
    // selected stay in the list but are switched off; the list is rebuilt when it has grown.
    if (!extra.empty() &&
        e.state->copper.size() > base_copper.size() + extra.size() * 2 + 256) {
      e.state->copper = base_copper;
      e.state->index = *base_index;
      overlay_objects.clear();
    }
    e.copper_enabled.assign(e.state->copper.size(), 0);
    std::fill(e.copper_enabled.begin(),
              e.copper_enabled.begin() + base_copper.size(), uint8_t(1));
    for (auto metal : extra) {
      auto key = copper_key(metal);
      auto found = overlay_objects.find(key);
      uint32_t id;
      if (found == overlay_objects.end()) {
        id = uint32_t(e.state->copper.size());
        e.state->copper.push_back(metal);
        e.state->index.insert(metal, id);
        e.copper_enabled.push_back(1);
        overlay_objects.emplace(key, id);
      } else {
        id = found->second;
        e.copper_enabled[id] = 1;
      }
    }
  }
  bool occupancy_legal(const pcbdc_copper &metal) override {
    auto &e = evaluator;
    if (occupancy_seen.size() < e.state->copper.size())
      occupancy_seen.resize(e.state->copper.size());
    if (++occupancy_generation == 0) {
      std::fill(occupancy_seen.begin(), occupancy_seen.end(), 0);
      ++occupancy_generation;
    }
    auto r =
        metal.width_nm / 2 +
        std::max({e.max_clearance,
                  e.candidate.db->design->rules()->hole_clearance_nm(),
                  e.candidate.db->design->rules()->pad_hole_clearance_nm()}) +
        2;
    Bounds area{
        std::min(metal.x1, metal.x2) - r, std::min(metal.y1, metal.y2) - r,
        std::max(metal.x1, metal.x2) + r, std::max(metal.y1, metal.y2) + r};
    bool clear = true;
    e.state->index.cells(area, metal.layers, [&](size_t cell) {
      if (!clear)
        return;
      auto page = e.state->index.pages[cell / 64];
      if (!page || !page->cells[cell % 64])
        return;
      for (auto i : *page->cells[cell % 64])
        if ((e.copper_enabled.empty() || e.copper_enabled[i]) &&
            occupancy_seen[i] != occupancy_generation) {
          occupancy_seen[i] = occupancy_generation;
          if (copper_conflict(*e.candidate.db, metal, e.state->copper[i])) {
            clear = false;
            break;
          }
        }
    });
#if defined(PCBDC_VERIFY_GEOMETRY)
    bool exhaustive = true;
    for (size_t i = 0; i < e.state->copper.size(); ++i)
      if ((e.copper_enabled.empty() || e.copper_enabled[i]) &&
          copper_conflict(*e.candidate.db, metal, e.state->copper[i])) {
        exhaustive = false;
        break;
      }
    require(clear == exhaustive,
            "Channel occupancy index disagrees with exhaustive exact geometry");
#endif
    return clear;
  }
  struct KeyHash {
    size_t operator()(const CopperKey &key) const {
      uint64_t value = 1469598103934665603ULL;
      std::apply(
          [&](auto... items) {
            ((value = std::rotl(value ^ uint64_t(items), 7) * 1099511628211ULL),
             ...);
          },
          key);
      return size_t(value);
    }
  };
  std::unordered_map<CopperKey, bool, KeyHash> static_legality;
  std::vector<uint8_t> static_enabled;
  bool has_overlay = false;
  bool legal(const std::vector<pcbdc_copper> &copper) override {
    auto &e = evaluator;
    try {
      for (size_t i = 0; i < copper.size(); ++i) {
        const auto &c = copper[i];
        auto key = copper_key(c);
        auto cached = e.explain_rejection ? static_legality.end()
                                          : static_legality.find(key);
        if (cached != static_legality.end() && !cached->second)
          return false;
        if (has_overlay && !occupancy_legal(c))
          return false;
        if (cached == static_legality.end()) {
          struct Restore {
            std::vector<uint8_t> &current, &saved;
            bool swapped;
            ~Restore() {
              if (swapped)
                current.swap(saved);
            }
          } restore{e.copper_enabled, static_enabled, has_overlay};
          if (has_overlay) {
            static_enabled.resize(e.state->copper.size(), 0);
            std::fill(static_enabled.begin(),
                      static_enabled.begin() + base_copper.size(), uint8_t(1));
            e.copper_enabled.swap(static_enabled);
          }
          bool ok = e.clear({c.x1, c.y1}, {c.x2, c.y2}, c.layers, c.width_nm,
                            c.net, c.drill_nm);
          if (!e.explain_rejection && static_legality.size() < 1'000'000)
            static_legality.emplace(key, ok);
          if (!ok) {
            if (e.explain_rejection) {
              require(e.rejection_kind, "Missing exact rejection witness");
              auto &hit = rejected_samples[{e.rejection_kind, e.rejection_object}];
              hit.sample = c;
              ++hit.attempts;
            }
            return false;
          }
        }
        for (size_t j = 0; j < i; ++j)
          if (copper_conflict(*e.candidate.db, c, copper[j]))
            return false;
      }
    } catch (const Stop &) {
      throw PlanGeometryStop();
    }
    return true;
  }
  std::vector<std::vector<RoutePoint>> ports(uint32_t id,
                                             uint32_t layer) override {
    auto key = std::pair{id, layer};
    if (auto it = cache.find(key); it != cache.end())
      return it->second;
    struct MaskScope {
      Evaluator &e;
      std::vector<uint8_t> previous;
      explicit MaskScope(Evaluator &value, size_t base)
          : e(value), previous(e.copper_enabled) {
        if (!e.copper_enabled.empty())
          std::fill(e.copper_enabled.begin() + base, e.copper_enabled.end(),
                    uint8_t(0));
      }
      ~MaskScope() { e.copper_enabled = std::move(previous); }
    } mask(evaluator,
           base_index ? base_copper.size() : evaluator.state->copper.size());
    auto &e = evaluator;
    const auto d = e.candidate.db->design;
    auto raw = d->pads()->Get(id);
    const auto net = raw->net();
    const auto source = e.candidate.pad(id);
    auto result = retained_access ? existing_access_ports(e.candidate, id, layer)
                                  : std::vector<std::vector<RoutePoint>>{};
    if (raw->copper_layers() & (uint32_t(1) << layer))
      result.push_back({{source, layer}});
    auto index = e.candidate.spatial(raw->component() / page_size);
    const auto &pad = index->prepared[id - index->first_pad];
    // Ways out of a pad are found on a finer local grid than the planning pitch, which
    // matters at fine-pitch rows (for example 0.5 mm flat-cable connectors).
    const int64_t step = 50'000;
    const auto base = std::max(pad.hx, pad.hy) +
                      geo::Real(d->rules()->via_diameter_nm()) / 2 +
                      d->rules()->same_net_pad_clearance_nm() + step + 2;
    for (auto direction : std::array<pcbdc_point, 8>{{{1, 0},
                                                   {-1, 0},
                                                   {0, 1},
                                                   {0, -1},
                                                   {1, 1},
                                                   {1, -1},
                                                   {-1, 1},
                                                   {-1, -1}}}) {
      auto length = std::hypot(double(direction.x), double(direction.y));
      for (int64_t extra : {0, 400'000, 800'000, 1'200'000}) {
        pcbdc_point end{
            std::llround((source.x + direction.x * (base + extra) / length) /
                         step) *
                step,
            std::llround((source.y + direction.y * (base + extra) / length) /
                         step) *
                step};
        for (uint32_t from = 0; from < d->layers()->size(); ++from)
          if ((raw->copper_layers() &
               d->nets()->Get(uint32_t(net))->allowed_layers()) &
              (uint32_t(1) << from)) {
            std::vector<RoutePoint> path{{source, from}, {end, from}};
            if (from != layer)
              path.push_back({end, layer});
            const auto r = d->rules(); (void)r;
            std::vector<pcbdc_copper> copper{
                {source.x, source.y, end.x, end.y,
                 std::max<int64_t>(d->nets()->Get(uint32_t(net))->width_nm(),
                                   e.layer_min(int32_t(net), uint32_t(1) << from)), 0, net,
                 uint32_t(1) << from}};
            if (from != layer)
              copper.push_back({end.x, end.y, end.x, end.y,
                                r->via_diameter_nm(), r->via_drill_nm(), net,
                                e.full_layers});
            if (legal(copper))
              result.push_back(std::move(path));
          }
      }
    }
    cache.emplace(key, result);
    return result;
  }
};
std::unique_ptr<PlanGeometry> plan_geometry(const Candidate &c, double seconds,
                                            int64_t grid, bool retain_copper) {
  return std::make_unique<ExactPlanGeometry>(c, seconds, grid, retain_copper);
}

// Copper restored from a file made by another build of the engine is not trusted as it is.
// This re-tests every piece with the current rules and re-audits it, then marks it as current.
void revalidate_checked_seed(Candidate &c) {
  require(c.routing && c.routing->pose_digest == c.pose_digest(),
          "Checked seed has stale placement");
  require(placement_valid(c), "Checked seed requires legal placement");
  const auto physical = c.digest();
  const auto old = c.routing;
  Candidate source = c;
  source.repair_contract.reset();
  source.global_plan.reset();
  Evaluator evaluator(
      source,
      pcbdc_route_options{100'000'000, 1'000'000'000, 30, 100'000, 0, 2'000'000, 0, 0, 0, 0, 0, 0},
      PCBDC_ROUTE_FRESH);
  for (auto metal : old->copper) {
    evaluator.budget();
    require(evaluator.clear({metal.x1, metal.y1}, {metal.x2, metal.y2},
                            metal.layers, metal.width_nm, metal.net,
                            metal.drill_nm),
            "Checked seed fails current exact copper validation");
    evaluator.state->index.insert(metal,
                                  uint32_t(evaluator.state->copper.size()));
    evaluator.state->copper.push_back(metal);
  }
  auto graph = audit_connectivity(source, *evaluator.state, false);
  require(graph->verified, "Checked seed contact audit failed");
  std::vector<uint8_t> touches(graph->components.size());
  if (auto planes = c.db->design->planes())
    for (auto plane : *planes) {
      auto outline = geo::loop(plane->outline());
      auto covered = [&](pcbdc_point p) {
        if (!geo::polygon_inside(geo::point(p), outline))
          return false;
        for (auto hole : *plane->holes())
          if (geo::polygon_inside(geo::point(p), geo::loop(hole)))
            return false;
        return true;
      };
      for (uint32_t pad = 0; pad < c.db->design->pads()->size(); ++pad) {
        auto raw = c.db->design->pads()->Get(pad);
        if (raw->net() == int32_t(plane->net()) &&
            (raw->copper_layers() & (uint32_t(1) << plane->layer())) &&
            covered(c.pad(pad)))
          touches[graph->components[pad]] = 1;
      }
      for (size_t i = 0; i < evaluator.state->copper.size(); ++i) {
        auto metal = evaluator.state->copper[i];
        if (metal.net == int32_t(plane->net()) &&
            (metal.layers & (uint32_t(1) << plane->layer())) &&
            (covered({metal.x1, metal.y1}) ||
             (plane->trunk() && covered({metal.x2, metal.y2}))))
          touches[graph->components[c.db->design->pads()->size() + i]] = 1;
      }
    }
  auto plane_nets = declared_plane_nets(*c.db);
  auto trunk_nets = trunk_plane_nets(*c.db);
  for (const auto &[net, pads] : graph->groups) {
    auto root = evaluator.state->roots[net];
    if (root == none) {
      root = pads.front();
      evaluator.state->roots[net] = root;
    }
    for (auto pad : pads) {
      evaluator.state->attempted[pad] = 1;
      evaluator.state->connected[pad] =
          graph->components[pad] == graph->components[root];
      if (plane_nets[net] && (!c.db->design->nets()->Get(net)->require_explicit_copper() || trunk_nets[net]) && touches[graph->components[pad]])
        evaluator.tapped[pad] = 1;
    }
  }
  evaluator.state->flags |= PCBDC_ROUTE_RETAINED_SEED;
  Hash imported_key;
  imported_key.add(evaluator.state->evaluation_key.data(),
                   evaluator.state->evaluation_key.size());
  imported_key.add(physical.data(), physical.size());
  imported_key.integer(PCBDC_ROUTE_RETAINED_SEED);
  evaluator.state->evaluation_key = imported_key.finish();
  evaluator.state->reuse_reason = "checked-seed-revalidated";
  evaluator.state->termination = "checked-seed-revalidated";
  c.routing = evaluator.finish();
  c.dirty.reset();
  require(c.digest() == physical,
          "Checked seed validation changed physical copper");
}

// What a planner that keeps the existing copper needs: groups, plane access, copper per pad.
PlanningSeed planning_seed(const Candidate &c) {
  require(c.routing && c.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT &&
              c.routing->pose_digest == c.pose_digest(),
          "Replanning requires current native copper");
  auto graph = c.routing->connectivity;
  if (!graph)
    graph = audit_connectivity(c, *c.routing, false);
  require(graph->verified,
          "Replanning requires an audited native contact partition");
  PlanningSeed result;
  result.physical_digest = c.digest();
  result.plane_access = c.routing->plane_access;
  result.copper = c.routing->copper;
  for (const auto &[net, pads] : graph->groups) {
    (void)net;
    result.groups.push_back(pads);
  }
  std::map<uint32_t, uint32_t> owner;
  for (const auto &[net, pads] : graph->groups) {
    (void)net;
    if (!pads.empty())
      owner[graph->components[pads.front()]] = pads.front();
  }
  for (size_t i = 0; i < c.routing->copper.size(); ++i) {
    auto found =
        owner.find(graph->components[c.db->design->pads()->size() + i]);
    if (found != owner.end())
      result.tree_copper.push_back({found->second, c.routing->copper[i]});
  }
  return result;
}

// JSON report of the candidate's routing state (pcbdc_routing_report, and the result of every
// routing call).
std::string routing_report(const Candidate &c) {
  if (!c.routing)
    return "{\"status\":\"not-routed\"}";
  const auto &s = *c.routing;
  uint32_t required = 0, connected = 0, attempted = 0, vias = 0;
  long double length = 0;
  for (uint32_t i = 0; i < s.connected.size(); ++i)
    if (c.db->design->pads()->Get(i)->net() >= 0) {
      ++required;
      connected += s.connected[i] != 0;
      attempted += s.attempted[i] != 0;
    }
  for (const auto &item : s.copper) {
    if (item.drill_nm)
      ++vias;
    else
      length += std::hypot(geo::Real(item.x2 - item.x1),
                           geo::Real(item.y2 - item.y1));
  }
  const bool stale = s.pose_digest != c.pose_digest();
  const bool stale_evaluator = s.evaluator_key != PCBDC_BUILD_FINGERPRINT;
  const bool complete = !stale && !stale_evaluator && s.connectivity &&
                        s.connectivity->verified &&
                        !s.connectivity->unresolved_pads;
  uint32_t signal_unresolved = 0, plane_unresolved = 0;
  if (s.connectivity && s.connectivity->verified) {
    const auto d = c.db->design;
    std::vector<uint32_t> total(d->nets()->size()), largest(total.size());
    std::vector<uint8_t> plane(total.size());
    if (d->planes())
      for (auto p : *d->planes())
        plane[p->net()] = 1;
    for (const auto &[n, pads] : s.connectivity->groups) {
      total[n] += uint32_t(pads.size());
      largest[n] = std::max(largest[n], uint32_t(pads.size()));
    }
    for (size_t n = 0; n < total.size(); ++n)
      (plane[n] ? plane_unresolved : signal_unresolved) +=
          total[n] - largest[n];
  }
  std::ostringstream out;
  out << "{\"status\":\""
      << (stale_evaluator ? "stale-after-evaluator-change"
          : stale         ? "stale-after-placement-change"
          : complete      ? "native-connectivity-proposal"
                          : "native-partial")
      << "\",\"pcb_verified\":false,\"required_pads\":" << required
      << ",\"connected_pad_witnesses\":" << connected
      << ",\"attempted_pads\":" << attempted
      << ",\"untested_pads\":" << required - attempted
      << ",\"source_placement_verified\":false,\"routing_state_digest\":\""
      << routing_state_digest(c.routing) << "\",\"evaluator_key\":\""
      << s.evaluator_key << "\",\"current_evaluator_key\":\""
      << PCBDC_BUILD_FINGERPRINT << "\""
      << ",\"evaluation_key\":\"" << s.evaluation_key << "\""
      << ",\"detailed\":" << s.detail_report
      << ",\"unresolved_construction_witnesses\":" << required - connected
      << ",\"native_signal_unresolved_pads\":"
      << (!stale && !stale_evaluator && s.connectivity &&
                  s.connectivity->verified
              ? int64_t(signal_unresolved)
              : -1)
      << ",\"native_plane_unresolved_pads\":"
      << (!stale && !stale_evaluator && s.connectivity &&
                  s.connectivity->verified
              ? int64_t(plane_unresolved)
              : -1)
      << ",\"unresolved_pads\":"
      << (!stale && !stale_evaluator && s.connectivity &&
                  s.connectivity->verified
              ? int64_t(s.connectivity->unresolved_pads)
              : -1)
      << ",\"outcome\":\"" << (complete ? "complete" : "partial") << "\""
      << ",\"connectivity\":"
      << (s.connectivity && !stale && !stale_evaluator
              ? connectivity_json(*s.connectivity)
              : "{\"verified\":false}")
      << ",\"copper_objects\":" << s.copper.size() << ",\"vias\":" << vias
      << ",\"wire_nm\":" << static_cast<double>(length)
      << ",\"expansions\":" << s.expansions
      << ",\"geometry_queries\":" << s.predicates
      << ",\"pattern_attempts\":" << s.patterns
      << ",\"maze_searches\":" << s.searches
      << ",\"inherited_copper\":" << s.inherited
      << ",\"invalidated_copper\":" << s.invalidated
      << ",\"dirty_regions\":" << s.dirty_regions
      << ",\"evaluation_flags\":" << s.flags << ",\"pad_tests\":" << s.pad_tests
      << ",\"copper_tests\":" << s.copper_tests
      << ",\"workspace_bytes\":" << s.workspace_bytes
      << ",\"workspace_reused\":" << (s.workspace_reused ? "true" : "false")
      << ",\"joint_access\":{\"groups\":" << s.access_groups
      << ",\"compatible_groups\":" << s.access_groups_complete
      << ",\"choices\":" << s.access_choices
      << ",\"sample_deficits\":" << s.access_deficits
      << ",\"search_nodes\":" << s.access_search_nodes
      << ",\"sampled_access_losses\":" << s.access_losses
      << ",\"seconds\":" << s.access_s
      << ",\"scope\":\"bounded package-local proposal assignment; full maze "
         "fallback retained\"}"
      << ",\"invalidated_nets\":[";
  for (size_t i = 0; i < s.invalidated_nets.size(); ++i) {
    if (i)
      out << ',';
    out << s.invalidated_nets[i];
  }
  out << ']' << ",\"reuse_reason\":\"" << s.reuse_reason << "\""
      << ",\"policy\":{\"grid_nm\":" << s.policy.grid_nm
      << ",\"via_cost_nm\":" << s.policy.via_cost_nm
      << ",\"seed\":" << s.policy.seed
      << ",\"expansion_budget\":" << s.policy.expansion_budget
      << ",\"predicate_budget\":" << s.policy.predicate_budget
      << ",\"seconds\":" << s.policy.seconds << "}"
      << ",\"elapsed_s\":" << s.elapsed_s << ",\"termination\":\""
      << s.termination << "\"}";
  return out.str();
}
// ---- Part 8: files that build on Evaluator ----
// Included here, inside namespace pcbdc::native, in dependency order: package_access.hpp uses
// packages.hpp, and cleanup, polish and local repair use both.
#include "packages.hpp"
#include "package_access.hpp"
#include "cleanup.hpp"
#include "polish.hpp"
#include "local_repair.hpp"
#include "planes.hpp"
} // namespace pcbdc::native

// ---- Part 9: exported functions ----
// Each validates its arguments, runs the operation on the candidate (or on a copy that
// replaces it on success) and returns a JSON report through the thread-local `response`.
extern "C" {
const char *pcbdc_local_repair(pcbdc_candidate *c, pcbdc_route_options options,
    uint32_t a, uint32_t b, int64_t radius_nm, uint32_t ripup,
    const char *physical_digest) {
  return guard([&]() -> const char * {
    require(c && physical_digest && c->value.digest()==physical_digest,
            "Stale/missing local repair source");
    response=package::bounded(options.seconds,[&](auto &) {
      return local_repair(c->value,options,a,b,radius_nm,ripup);
    });
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
const char *pcbdc_cleanup_copper(pcbdc_candidate *c, double seconds) {
  return guard([&]() -> const char * {
    require(c, "Null cleanup candidate");
    response = package::bounded(seconds, [&](auto &) {
      return cleanup_copper(c->value, seconds);
    });
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
const char *pcbdc_cleanup_copper_final(pcbdc_candidate *c, double seconds) {
  return guard([&]() -> const char * {
    require(c, "Null cleanup candidate");
    response = package::bounded(seconds, [&](auto &) {
      return cleanup_copper(c->value, seconds, true);
    });
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
const char *pcbdc_polish_copper(pcbdc_candidate *c, double seconds) {
  return guard([&]() -> const char * {
    require(c, "Null polish candidate");
    response = package::bounded(seconds, [&](auto &) {
      return polish_copper(c->value, seconds);
    });
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
const char *pcbdc_access_conflict_graph(const pcbdc_candidate *c,const pcbdc_copper *metal,
    const uint32_t *alternatives,const uint32_t *terminals,size_t count,double seconds) {
  return guard([&]() -> const char * {
    require(c && metal && alternatives && terminals && count && count<=100000 &&
            std::isfinite(seconds) && seconds>0 && seconds<=30,"Invalid access conflict query");
    const auto &candidate=c->value;
    const auto d=candidate.db->design;
    using Clock=std::chrono::steady_clock;
    const auto until=Clock::now()+std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(seconds));
    int64_t gap=std::max(d->rules()->hole_clearance_nm(),d->rules()->pad_hole_clearance_nm());
    for(auto n:*d->nets())gap=std::max(gap,n->clearance_nm());
    std::vector<Bounds> bounds(count);
    std::vector<size_t> order(count);std::iota(order.begin(),order.end(),0);
    for(size_t i=0;i<count;++i) {
      const auto &m=metal[i];
      require(terminals[i]<d->pads()->size() && m.net==d->pads()->Get(terminals[i])->net() &&
              m.net>=0 && m.width_nm>0 && m.width_nm<=coordinate_limit && m.drill_nm>=0 && m.drill_nm<=m.width_nm && m.layers &&
              m.x1>=-coordinate_limit && m.x1<=coordinate_limit && m.x2>=-coordinate_limit && m.x2<=coordinate_limit &&
              m.y1>=-coordinate_limit && m.y1<=coordinate_limit && m.y2>=-coordinate_limit && m.y2<=coordinate_limit,
              "Invalid access conflict geometry or terminal/net binding");
      bounds[i]=package::bounds(m,gap+2);
    }
    std::sort(order.begin(),order.end(),[&](auto a,auto b){return bounds[a].x1<bounds[b].x1;});
    std::set<std::pair<uint32_t,uint32_t>> pairs;
    uint64_t queries=0,exact=0;
    for(size_t a=0;a<count;++a) {
      require(Clock::now()<until,"Access conflict query deadline; incomplete graph discarded");
      auto i=order[a];
      for(size_t b=a+1;b<count && bounds[order[b]].x1<=bounds[i].x2;++b) {
        if((++queries&4095)==0)require(Clock::now()<until,"Access conflict query deadline; incomplete graph discarded");
        auto j=order[b];
        if(terminals[i]==terminals[j] || !(metal[i].layers&metal[j].layers) || !bounds[i].meets(bounds[j]))continue;
        auto pair=std::minmax(alternatives[i],alternatives[j]);
        if(pairs.contains(pair))continue;
        ++exact;
        if(copper_conflict(*candidate.db,metal[i],metal[j])) {
          require(pairs.size()<2000000,"Access conflict output memory limit; incomplete graph discarded");
          pairs.insert(pair);
        }
      }
    }
    std::ostringstream out;out<<"{\"complete\":true,\"record_count\":"<<count
        <<",\"broad_queries\":"<<queries<<",\"exact_tests\":"<<exact<<",\"conflicts\":[";
    bool first=true;for(auto [a,b]:pairs){if(!first)out<<',';first=false;out<<'['<<a<<','<<b<<']';}
    out<<"]}";response=out.str();return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_copper_legality(const pcbdc_candidate *c,const pcbdc_copper *metal,size_t count,
    uint32_t ignore_routed_copper,double seconds) {
  return guard([&]() -> const char * {
    require(c && metal && count && count<=200000 && ignore_routed_copper<=1 &&
            std::isfinite(seconds) && seconds>0 && seconds<=60,"Invalid copper legality query");
    const auto &candidate=c->value;
    const auto d=candidate.db->design;
    for(size_t i=0;i<count;++i) {
      const auto &m=metal[i];
      require(m.net>=0 && uint32_t(m.net)<d->nets()->size() && m.width_nm>0 && m.width_nm<=coordinate_limit &&
              m.drill_nm>=0 && m.drill_nm<=m.width_nm && m.layers &&
              m.x1>=-coordinate_limit && m.x1<=coordinate_limit && m.x2>=-coordinate_limit && m.x2<=coordinate_limit &&
              m.y1>=-coordinate_limit && m.y1<=coordinate_limit && m.y2>=-coordinate_limit && m.y2<=coordinate_limit,
              "Invalid copper legality geometry");
    }
    // This call only tests pieces and lays nothing, so the repair contract (and its
    // requirement that the copper was made by this build) is dropped from the copy it uses.
    Candidate probe=candidate;
    probe.repair_contract.reset();
    Evaluator e(probe,{100'000'000,1'000'000'000,seconds,50'000,0,2'000'000,0,0,0,0,0,0},0);
    if(candidate.routing) {
      e.state->copper=candidate.routing->copper;
      e.state->index=candidate.routing->index;
    }
    e.explain_rejection=true;
    if(ignore_routed_copper)e.copper_enabled.assign(e.state->copper.size(),0);
    std::ostringstream out;
    out<<"{\"complete\":true,\"count\":"<<count<<",\"routed_copper\":"<<e.state->copper.size()
       <<",\"ignored_routed_copper\":"<<(ignore_routed_copper?"true":"false")<<",\"results\":[";
    for(size_t i=0;i<count;++i) {
      const auto &m=metal[i];
      bool ok=false;
      try {ok=e.clear({m.x1,m.y1},{m.x2,m.y2},m.layers,m.width_nm,m.net,m.drill_nm);}
      catch(const Stop &) {require(false,"Copper legality budget exhausted; incomplete result discarded");}
      if(i)out<<',';
      if(ok)out<<"[1,null,null]";
      else {
        out<<"[0,\""<<(e.rejection_kind?e.rejection_kind:"unknown")<<"\",";
        if(e.rejection_object==none)out<<"null"; else out<<e.rejection_object;
        out<<']';
      }
    }
    out<<"]}";response=out.str();return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_report(const pcbdc_candidate *c) {
  return guard([&]() -> const char * {require(c,"Null candidate");response=access_report(c->value);return response.c_str();},static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_replace(pcbdc_candidate *c,const char *token,double seconds) {
  return guard([&]() -> const char * {
    require(c && token && std::strlen(token)==64 && std::isfinite(seconds) && seconds>0 && seconds<=120,"Invalid combined package/access request");
    const auto started=std::chrono::steady_clock::now();Candidate origin=c->value,staged=origin;
    package::current(origin);
    package::bounded(std::min(30.0,seconds),[&](auto &deadline){package::apply(staged,token,deadline);});
    const auto package_physical=staged.digest();
    auto remaining=seconds-std::chrono::duration<double>(std::chrono::steady_clock::now()-started).count();
    require(remaining>0,"Combined package/access budget exhausted; transaction rolled back");
    auto diagnosis=package_access::realize(staged,remaining,&origin);
    auto reply="{\"geometry_committed\":true,\"requires_independent_check\":true,\"source_physical_digest\":\""+origin.digest()+
        "\",\"package_physical_digest\":\""+package_physical+"\",\"proposal_token\":\""+token+"\",\"state\":"+access_report(staged)+",\"diagnosis\":"+diagnosis+"}";
    require(std::chrono::duration<double>(std::chrono::steady_clock::now()-started).count()<seconds,"Combined package/access budget exhausted; transaction rolled back");
    c->value=std::move(staged);response=std::move(reply);return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_negotiate(pcbdc_candidate *c,uint64_t plan,uint32_t root,uint32_t target,double seconds) {
  return guard([&]() -> const char * {
    require(c && std::isfinite(seconds) && seconds>0 && seconds<=30,"Invalid joint bank request");
    Candidate staged=c->value;
    std::string reply;
    try {reply=package_access::negotiate(staged,plan,root,target,seconds);}
    catch(const package::Deadline::Exhausted &) {throw std::runtime_error("Joint bank deadline exhausted; transaction rolled back");}
    catch(const Stop &) {throw std::runtime_error("Joint bank exact work/deadline budget exhausted; transaction rolled back");}
    c->value=std::move(staged);response=std::move(reply);return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_realize(pcbdc_candidate *c,double seconds) {
  return guard([&]() -> const char * {
    require(c && std::isfinite(seconds) && seconds>0 && seconds<=120,"Invalid package access budget");
    auto diagnosis=package_access::realize(c->value,seconds);
    response="{\"geometry_committed\":true,\"state\":"+access_report(c->value)+",\"diagnosis\":"+diagnosis+"}";return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_realize_transitions(pcbdc_candidate *c,double seconds) {
  return guard([&]() -> const char * {
    require(c && std::isfinite(seconds) && seconds>0 && seconds<=120,"Invalid experimental access budget");
    auto diagnosis=package_access::realize(c->value,seconds,nullptr,true);
    response="{\"geometry_committed\":true,\"state\":"+access_report(c->value)+",\"diagnosis\":"+diagnosis+"}";
    return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_realize_policy(pcbdc_candidate *c,double seconds,uint32_t nodes,uint32_t flags) {
  return guard([&]() -> const char * {
    require(c && std::isfinite(seconds) && seconds>0 && seconds<=120 && nodes<=128 && flags<=7 &&
            !((flags & 4) && nodes),
            "Invalid access realization policy");
    auto diagnosis=package_access::realize(c->value,seconds,nullptr,flags & 4,nodes,{},{},flags & 1,!(flags & 2));
    response="{\"geometry_committed\":true,\"state\":"+access_report(c->value)+",\"diagnosis\":"+diagnosis+"}";
    return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_realize_scaled(pcbdc_candidate *c,double seconds,uint32_t nodes,uint32_t flags,double multiplier) {
  return guard([&]() -> const char * {
    require(c && std::isfinite(seconds) && seconds>0 && seconds<=120 && nodes<=128 && flags<=7 &&
            !((flags & 4) && nodes) && std::isfinite(multiplier) && multiplier>=.5 && multiplier<=3,
            "Invalid scaled access realization policy");
    auto diagnosis=package_access::realize(c->value,seconds,nullptr,flags & 4,nodes,{},{},flags & 1,!(flags & 2),multiplier);
    response="{\"geometry_committed\":true,\"state\":"+access_report(c->value)+",\"diagnosis\":"+diagnosis+"}";
    return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_realize_conflicts(pcbdc_candidate *c,double seconds,uint32_t nodes) {
  return guard([&]() -> const char * {
    require(c && std::isfinite(seconds) && seconds>0 && seconds<=120 && nodes>0 && nodes<=128,
            "Invalid experimental conflict search budget");
    auto diagnosis=package_access::realize(c->value,seconds,nullptr,false,nodes);
    response="{\"geometry_committed\":true,\"state\":"+access_report(c->value)+",\"diagnosis\":"+diagnosis+"}";
    return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_feedback(pcbdc_candidate *c,const uint32_t *pads,size_t count,
                                       double seconds,uint32_t nodes) {
  return guard([&]() -> const char * {
    require(c && pads && count && count<=64 && std::isfinite(seconds) && seconds>0 && seconds<=30
            && nodes && nodes<=128,"Invalid bounded access feedback request");
    Candidate staged=c->value;
    std::string reply;
    try {reply=package_access::feedback(staged,pads,count,seconds,nodes);}
    catch(const package::Deadline::Exhausted &) {throw std::runtime_error("Access feedback deadline; transaction rolled back");}
    catch(const Stop &) {throw std::runtime_error("Access feedback work budget; transaction rolled back");}
    c->value=std::move(staged);response=std::move(reply);return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_access_audit(const pcbdc_candidate *c,double seconds) {
  return guard([&]() -> const char * {
    require(c && std::isfinite(seconds) && seconds>0 && seconds<=120,"Invalid package access budget");
    package::current(c->value);
    package_access::Work work(c->value,seconds);work.run();response=work.report();return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_report(const pcbdc_candidate *c) {
  return guard([&]() -> const char * {require(c,"Null candidate");response=package_report(c->value);return response.c_str();},static_cast<const char *>(nullptr));
}
const char *pcbdc_package_capture(pcbdc_candidate *c,const uint32_t *components,size_t count,double seconds) {
  return guard([&]() -> const char * {
    require(c,"Null candidate");
    auto id=package::bounded(seconds,[&](auto &deadline){return package::capture(c->value,components,count,deadline);});
    response="{\"plan_id\":"+std::to_string(id)+",\"requires_independent_check\":true,\"state\":"+package_report(c->value)+"}";return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_capture_escapes(pcbdc_candidate *c,const uint32_t *components,size_t count,double seconds) {
  return guard([&]() -> const char * {
    require(c,"Null candidate");size_t canonicalized=0;auto id=package_access::capture_escapes(c->value,components,count,seconds,&canonicalized);
    response="{\"plan_id\":"+std::to_string(id)+",\"canonicalized_duplicate_records\":"+std::to_string(canonicalized)+",\"requires_independent_check\":true,\"state\":"+package_report(c->value)+"}";return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_prepare(pcbdc_candidate *c,uint64_t id,double seconds) {
  return guard([&]() -> const char * {
    require(c,"Null candidate");
    bool reused=package::bounded(seconds,[&](auto &deadline){return package::prepare(c->value,id,deadline);});
    response="{\"plan_id\":"+std::to_string(id)+",\"template_cache_hit\":"+(reused?"true":"false")+",\"cache_scope\":\"Generated deltas only; exact legality, contacts and checked groups revalidated\",\"state\":"+package_report(c->value)+"}";return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_prepare_targets(pcbdc_candidate *c,uint64_t id,const uint32_t *pads,size_t count,double seconds) {
  return guard([&]() -> const char * {
    require(c && pads && count && count<=c->value.db->design->pads()->size(),"Invalid package template target scope");
    std::vector<uint32_t> targets(pads,pads+count);
    bool reused=package::bounded(seconds,[&](auto &deadline){return package::prepare(c->value,id,deadline,targets);});
    response="{\"plan_id\":"+std::to_string(id)+",\"template_cache_hit\":"+(reused?"true":"false")+",\"state\":"+package_report(c->value)+"}";return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_package_apply(pcbdc_candidate *c,const char *token,double seconds) {
  return guard([&]() -> const char * {
    require(c && token,"Missing package proposal");
    require(std::strlen(token)==64,"Invalid package proposal token");
    package::bounded(seconds,[&](auto &deadline){package::apply(c->value,token,deadline);});
    response="{\"committed\":true,\"requires_independent_check\":true,\"state\":"+package_report(c->value)+"}";return response.c_str();
  },static_cast<const char *>(nullptr));
}
const char *pcbdc_access_audit(const pcbdc_candidate *input, double seconds) {
  return guard([&]() -> const char * {
    require(input && std::isfinite(seconds) && seconds > 0 && seconds <= 120,
            "Invalid access audit request");
    auto copy = input->value;
    require(bool(copy.routing), "Access audit requires retained copper");
    const auto original_physical = copy.digest();
    if (copy.routing->evaluator_key != PCBDC_BUILD_FINGERPRINT)
      revalidate_checked_seed(copy);
    require(copy.digest() == original_physical,
            "Access audit seed adoption changed geometry");
    ExactPlanGeometry geometry(copy, seconds, 100'000, true);
    auto &e = geometry.evaluator;
    e.explain_rejection = true;
    auto d = copy.db->design;
    std::vector<std::string> rows;
    bool complete = true;
    try {
      for (uint32_t id = 0; id < d->pads()->size(); ++id) {
        e.budget();
        auto pad = d->pads()->Get(id);
        geometry.rejected_samples.clear();
        std::ostringstream row;
        row << "{\"pad\":" << id << ",\"layers\":[";
        bool first_layer = true;
        if (pad->net() >= 0)
          for (uint32_t l = 0; l < d->layers()->size(); ++l) {
            auto net = d->nets()->Get(uint32_t(pad->net()));
            bool plane = false;
            for (auto p : *d->planes())
              plane |= p->net() == uint32_t(pad->net()) && p->layer() == l;
            if (!(net->allowed_layers() & (uint32_t(1) << l)) && !plane)
              continue;
            auto ports = geometry.ports(id, l);
            auto witness = std::find_if(ports.begin(), ports.end(),
                                       [](const auto &p) { return p.size() > 1; });
            auto count = std::count_if(ports.begin(), ports.end(),
                                      [](const auto &p) { return p.size() > 1; });
            if (!first_layer)
              row << ',';
            first_layer = false;
            row << "{\"layer\":" << l << ",\"nontrivial_samples\":" << count
                << ",\"pad_layer_available\":"
                << ((pad->copper_layers() & (uint32_t(1) << l)) ? "true" : "false")
                << ",\"sampled_escape\":[";
            if (witness != ports.end())
              for (size_t i = 0; i < witness->size(); ++i) {
                if (i)
                  row << ',';
                const auto &p = (*witness)[i];
                row << "{\"x\":" << p.point.x << ",\"y\":" << p.point.y
                    << ",\"layer\":" << p.layer << '}';
              }
            row << "],\"usable_boundary_verified\":false}";
          }
        row << "],\"sample_first_blockers\":[";
        bool first = true;
        for (const auto &[key, hit] : geometry.rejected_samples) {
          if (!first)
            row << ',';
          first = false;
          const auto &c = hit.sample;
          row << "{\"kind\":\"" << key.first << "\",\"object\":" << key.second
              << ",\"rejected_queries\":" << hit.attempts
              << ",\"sample\":{\"x1\":" << c.x1 << ",\"y1\":" << c.y1
              << ",\"x2\":" << c.x2 << ",\"y2\":" << c.y2
              << ",\"width_nm\":" << c.width_nm << ",\"drill_nm\":" << c.drill_nm
              << ",\"net\":" << c.net << ",\"layers\":" << c.layers << "}}";
        }
        row << "]}";
        rows.push_back(row.str());
      }
    } catch (const PlanGeometryStop &) {
      complete = false;
    } catch (const Stop &) {
      complete = false;
    }
    std::ostringstream out;
    out << "{\"version\":1,\"physical_digest\":\"" << original_physical
        << "\",\"evaluator_key\":\"" << PCBDC_BUILD_FINGERPRINT
        << "\",\"complete\":" << (complete ? "true" : "false")
        << ",\"termination\":\"" << (complete ? "completed-census" : e.state->termination)
        << "\",\"port_grid_nm\":50000,\"joint_plan_verified\":false,"
           "\"scope\":\"Existing radial samples against retained copper; first exact "
           "blocker per rejected query. Not exhaustive, joint, channel access or "
           "geometric impossibility proof. Copper ownership unproven/protected.\",\"pads\":[";
    for (size_t i = 0; i < rows.size(); ++i) {
      if (i)
        out << ',';
      out << rows[i];
    }
    out << "]}";
    response = out.str();
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
const char *pcbdc_route(pcbdc_candidate *c, pcbdc_route_options options) {
  return pcbdc_evaluate(c, options, 0, nullptr);
}
// Access realization for some pads only, for example the pins of fine-pitch packages before
// the rest of the board is planned.
const char *pcbdc_package_access_realize_pads(pcbdc_candidate *c, double seconds, uint32_t nodes,
                                           uint32_t flags, const uint32_t *pads, size_t count) {
  return guard([&]() -> const char * {
    require(c && pads && count && std::isfinite(seconds) && seconds > 0 && seconds <= 120 &&
            nodes <= 128 && flags <= 7 && !((flags & 4) && nodes),
            "Invalid scoped access realization request");
    std::set<uint32_t> scope;
    for (size_t i = 0; i < count; ++i) {
      require(pads[i] < c->value.db->design->pads()->size(), "Invalid access scope pad");
      scope.insert(pads[i]);
    }
    auto diagnosis = package_access::realize(c->value, seconds, nullptr, flags & 4, nodes, scope, {},
                                             flags & 1, !(flags & 2));
    response = "{\"geometry_committed\":true,\"scope_pads\":" + std::to_string(scope.size()) +
               ",\"state\":" + access_report(c->value) + ",\"diagnosis\":" + diagnosis + "}";
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
// Removes the routed copper of the given nets (escapes owned by the access state stay), so
// that a later plan can route them together with the connections they were blocking. The
// result needs an external check afterwards.
const char *pcbdc_rip_nets(pcbdc_candidate *c, const uint32_t *nets, size_t count) {
  return guard([&]() -> const char * {
    require(c && nets && count, "Missing nets to rip");
    const auto &old = c->value.routing;
    require(old && old->pose_digest == c->value.pose_digest() &&
                old->evaluator_key == PCBDC_BUILD_FINGERPRINT,
            "Rip-up requires current native copper");
    const auto d = c->value.db->design;
    std::vector<uint8_t> rip(d->nets()->size());
    for (size_t i = 0; i < count; ++i) {
      require(nets[i] < rip.size(), "Invalid net to rip");
      rip[nets[i]] = 1;
    }
    std::set<CopperKey> keep;
    for (auto m : protected_access_copper(c->value))
      keep.insert(copper_key(m));
    auto state = std::make_shared<RouteState>(c->value);
    state->policy = old->policy;
    state->flags = old->flags | PCBDC_ROUTE_RETAINED_SEED;
    state->guide_key = old->guide_key;
    state->connected = old->connected;
    state->attempted = old->attempted;
    state->plane_access = old->plane_access;
    state->roots = old->roots;
    uint32_t removed = 0;
    for (const auto &m : old->copper) {
      if (m.net >= 0 && rip[uint32_t(m.net)] && !keep.contains(copper_key(m))) {
        ++removed;
        continue;
      }
      state->index.insert(m, uint32_t(state->copper.size()));
      state->copper.push_back(m);
    }
    for (uint32_t n = 0; n < rip.size(); ++n) {
      if (!rip[n])
        continue;
      state->roots[n] = none;
      for (auto p = c->value.db->net_offsets[n]; p < c->value.db->net_offsets[n + 1]; ++p) {
        const auto pad = c->value.db->net_pads[p];
        state->connected[pad] = 0;
        state->attempted[pad] = 0;
        state->plane_access[pad] = 0;
      }
    }
    state->inherited = state->copper.size();
    state->invalidated = removed;
    for (uint32_t n = 0; n < rip.size(); ++n)
      if (rip[n])
        state->invalidated_nets.push_back(n);
    state->reuse_reason = "eviction-rip";
    state->termination = "ripped-for-replan";
    Hash key;
    key.add(old->evaluation_key.data(), old->evaluation_key.size());
    for (uint32_t n = 0; n < rip.size(); ++n)
      if (rip[n])
        key.integer(n, 4);
    state->evaluation_key = key.finish();
    state->connectivity = audit_connectivity(c->value, *state, false);
    if (c->value.repair_contract) {
      bool explicit_contract = false;
      for (auto n : *d->nets())
        explicit_contract |= n->require_explicit_copper();
      require(!explicit_contract ||
                  repair_contract_preserved(c->value, *c->value.repair_contract, *state, *state->connectivity),
              "Rip-up would split a protected explicit copper group; refused");
    }
    Candidate staged = c->value;
    if (staged.access && staged.access->active) {
      // An access record of a ripped net that relied on routed copper (not on an owned
      // escape) has lost its path: the pad goes back to having no access.
      auto access = std::make_shared<PackageAccessState>(*staged.access);
      for (auto &w : access->witnesses) {
        const auto net = d->pads()->Get(w.pad)->net();
        if (net < 0 || !rip[uint32_t(net)] || w.kind == "realized-channel" || w.kind == "uncovered")
          continue;
        if (std::any_of(access->owned.begin(), access->owned.end(),
                        [&](const auto &owned) { return owned.first == w.pad; }))
          continue;
        w.kind = "uncovered";
        w.path.clear();
        w.target = none;
        w.plane = -1;
        w.channel.reset();
        w.alternatives = 0;
      }
      staged.access = access;
    }
    package_routing_change(staged, state);
    staged.routing = std::move(state);
    access_routing_change(staged);
    staged.dirty.reset();
    c->value = std::move(staged);
    response = "{\"ripped_nets\":" + std::to_string(count) + ",\"removed_copper\":" + std::to_string(removed) +
               ",\"routing\":" + routing_report(c->value) + "}";
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
const char *pcbdc_plane_islands(const pcbdc_candidate *c, double seconds) {
  return guard([&]() -> const char * {
    require(c && std::isfinite(seconds) && seconds > 0 && seconds <= 120, "Invalid plane raster budget");
    response = plane_raster::islands(c->value, seconds).json;
    return response.c_str();
  }, static_cast<const char *>(nullptr));
}
pcbdc_cancel *pcbdc_cancel_create() {
  return guard([] { return new pcbdc_cancel; }, static_cast<pcbdc_cancel *>(nullptr));
}
void pcbdc_cancel_request(pcbdc_cancel *cancel) {
  if (cancel)
    cancel->requested.store(true, std::memory_order_relaxed);
}
void pcbdc_cancel_drop(pcbdc_cancel *cancel) { delete cancel; }
const char *pcbdc_evaluate(pcbdc_candidate *c, pcbdc_route_options options,
                        uint32_t flags, const pcbdc_cancel *cancel) {
  return guard(
      [&] {
        require(c, "Null candidate");
        require((flags & ~uint32_t(PCBDC_ROUTE_FRESH | PCBDC_ROUTE_NO_CACHE |
                                   PCBDC_ROUTE_GUIDED | PCBDC_ROUTE_REPAIR |
                                   PCBDC_ROUTE_PRIORITY_ONLY | PCBDC_ROUTE_BACKBONE_ONLY)) == 0,
                "Unknown evaluation flags");
        require(!(flags & PCBDC_ROUTE_BACKBONE_ONLY) || !(flags & PCBDC_ROUTE_GUIDED), "Backbone routing is unguided");
        require(!(flags & PCBDC_ROUTE_PRIORITY_ONLY) || !(flags & PCBDC_ROUTE_GUIDED),
                "Power skeleton routing is unguided");
        require(!(flags & PCBDC_ROUTE_REPAIR) || (flags & PCBDC_ROUTE_GUIDED),
                "Coupled repair requires global guides");
        for (size_t page = 0; page < c->value.pages.size(); ++page)
          for (const auto &pad : c->value.spatial(page)->prepared)
            if (!pad.supported)
              throw Unsupported(
                  "Detailed routing requires rect/circle/oval/roundrect pads "
                  "with zero copper/drill offsets");
        require(placement_valid(c->value),
                "Detailed routing requires a native-legal placement");
        Evaluator evaluator(c->value, options, flags, cancel);
        auto state = evaluator.run();
        if (c->value.repair_contract) {
          bool explicit_contract = false;
          for (auto n : *c->value.db->design->nets()) explicit_contract |= n->require_explicit_copper();
          if (explicit_contract)
            require(state->connectivity && repair_contract_preserved(c->value, *c->value.repair_contract, *state, *state->connectivity),
                    "Routing split a protected explicit copper group; rolled back");
        }
        Candidate staged=c->value;
        package_routing_change(staged, state);
        staged.routing = std::move(state);
        access_routing_change(staged);
        staged.dirty.reset();
        c->value=std::move(staged);
        response = routing_report(c->value);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_repair_links(pcbdc_candidate *c, pcbdc_route_options options,
                            const uint32_t *pairs, size_t count,
                            const char *physical_digest) {
  return guard(
      [&]() -> const char * {
        require(c && pairs && count && physical_digest,
                "Missing checked feedback");
        require(c->value.digest() == physical_digest,
                "Stale checked feedback physical digest");
        const auto d = c->value.db->design;
        require(count <= d->pads()->size(), "Feedback pair budget exceeded");
        for (size_t i = 0; i < count; ++i) {
          const auto a = pairs[2 * i], b = pairs[2 * i + 1];
          require(a < d->pads()->size() && b < d->pads()->size() && a != b,
                  "Invalid feedback endpoint");
          require(d->pads()->Get(a)->net() >= 0 &&
                      d->pads()->Get(a)->net() == d->pads()->Get(b)->net(),
                  "Feedback cannot change net identity");
        }
        require(placement_valid(c->value),
                "Feedback repair requires legal placement");
        Evaluator evaluator(c->value, options,
                            c->value.global_plan ? PCBDC_ROUTE_GUIDED : 0);
        auto result = evaluator.run_links(pairs, count);
        Candidate staged=c->value;
        package_routing_change(staged, result);
        staged.routing = std::move(result);
        access_routing_change(staged);
        staged.dirty.reset();
        c->value=std::move(staged);
        response = routing_report(c->value);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_set_repair_contract(pcbdc_candidate *c, const uint32_t *pads,
                                   size_t count, const uint32_t *offsets,
                                   size_t groups, const char *physical,
                                   const char *board) {
  return guard(
      [&]() -> const char * {
        require(c && pads && offsets && physical && board && groups &&
                    count <= c->value.db->design->pads()->size(),
                "Missing/invalid checked repair contract");
        require(
            c->value.routing &&
                c->value.routing->pose_digest == c->value.pose_digest(),
            "Checked repair contract requires native copper at this placement");
        require(c->value.digest() == physical, "Stale checked physical digest");
        require(groups <= count, "Invalid checked group count");
        require(offsets[0] == 0 && offsets[groups] == count,
                "Invalid checked group offsets");
        Candidate staged = c->value;
        const bool adopted =
            staged.routing->evaluator_key != PCBDC_BUILD_FINGERPRINT;
        if (adopted)
          revalidate_checked_seed(staged);
        auto contract = std::make_shared<RepairContract>();
        contract->source_physical_digest = physical;
        contract->board_sha256 = board;
        contract->pose_digest = c->value.pose_digest();
        for (size_t i = 0; i < groups; ++i) {
          require(offsets[i] < offsets[i + 1] && offsets[i + 1] <= count,
                  "Invalid checked group span");
          contract->groups.emplace_back(pads + offsets[i],
                                        pads + offsets[i + 1]);
          std::sort(contract->groups.back().begin(),
                    contract->groups.back().end());
        }
        std::sort(contract->groups.begin(), contract->groups.end());
        auto planes = declared_plane_nets(*c->value.db);
        for (auto metal : staged.routing->copper)
          if (planes[uint32_t(metal.net)])
            contract->plane_copper.push_back(metal);
        contract->digest = repair_contract_digest(*contract);
        validate_repair_contract(c->value, *contract);
        auto graph = staged.routing->connectivity;
        if (!graph)
          graph = audit_connectivity(staged, *staged.routing, false);
        require(repair_contract_preserved(staged, *contract, *staged.routing,
                                          *graph),
                "Checked signal partition disagrees with native copper");
        c->value.routing = staged.routing;
        c->value.repair_contract = contract;
        response =
            "{\"version\":1,\"digest\":\"" + contract->digest +
            "\",\"adopted_checked_seed\":" + (adopted ? "true" : "false") +
            ",\"zone_fill_verified\":false}";
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_connectivity(const pcbdc_candidate *c) {
  return guard(
      [&]() -> const char * {
        require(c && c->value.routing, "No routing to audit");
        const auto &s = *c->value.routing;
        require(s.pose_digest == c->value.pose_digest() &&
                    s.evaluator_key == PCBDC_BUILD_FINGERPRINT,
                "Cannot audit stale routing");
        auto graph = s.connectivity;
        if (!graph || !graph->verified)
          graph = audit_connectivity(c->value, s,
                                     (s.flags & PCBDC_ROUTE_NO_CACHE) != 0);
        response = connectivity_json(*graph);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_routing_report(const pcbdc_candidate *c) {
  return guard(
      [&] {
        require(c, "Null candidate");
        response = routing_report(c->value);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
int pcbdc_copper_count(const pcbdc_candidate *c) {
  return guard(
      [&] {
        require(c, "Null candidate");
        require(
            !c->value.routing ||
                (c->value.routing->pose_digest == c->value.pose_digest() &&
                 c->value.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT),
            "Routing state is stale; reevaluate before accessing copper");
        return c->value.routing
                   ? static_cast<int>(c->value.routing->copper.size())
                   : 0;
      },
      -1);
}
int pcbdc_get_copper(const pcbdc_candidate *c, pcbdc_copper *output, size_t count) {
  return guard(
      [&] {
        require(c && (output || !count), "Null copper query");
        require(
            !c->value.routing ||
                (c->value.routing->pose_digest == c->value.pose_digest() &&
                 c->value.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT),
            "Routing state is stale; reevaluate before accessing copper");
        require(count ==
                    (c->value.routing ? c->value.routing->copper.size() : 0),
                "Copper buffer count mismatch");
        if (count)
          std::copy(c->value.routing->copper.begin(),
                    c->value.routing->copper.end(), output);
        return 0;
      },
      -1);
}
}
