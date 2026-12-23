// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
#include <functional>
#include <map>
#include <set>
// Channel routing for the coordinated planner: free space as intervals, and a search through it.
//
// Not a standalone header. global.cpp includes it after GlobalPlanner (it uses GlobalResources,
// Clock and gg), just before coordinated.hpp. It includes channel_scene.hpp in the middle of
// namespace channel, after Footprints.
//
// On every grid row of every layer and width class, the free cells form intervals (spans).
// Intervals that line up over consecutive rows form a region: a channel a track can run through.
// A grid coordinate inside an interval is a place a track may be put; it is not one track of
// capacity, and nothing here counts how many tracks fit.
//
// Parts, in order:
//   1. ChannelResources: the static intervals and regions of a board, shared between candidates
//   2. namespace channel: Port and Result (input and output of one search); capsule_x
//   3. Footprints: which cells of a row a piece of copper blocks, per width class (cached)
//   4. Scene (channel_scene.hpp): the copper currently selected, as blocked intervals per row
//   5. Query: one search for one net. Graph is the free space left for that net; then access
//      (ports onto the graph), build_goal_field and heuristic, the moves vertical, horizontal,
//      via and layer_neighbors, connected_accesses, and route (the A* search itself)
namespace pcbdc::native {
struct ChannelResources {
  struct Span {
    int32_t lo, hi;
  };
  struct Region {
    uint32_t wc, layer;
    int32_t lo, hi, y1, y2;
  };
  std::string key;
  std::vector<std::vector<Span>> rows;
  std::vector<Region> regions;
  std::vector<std::vector<Span>> via_rows;
  uint64_t intervals = 0, gates = 0, bytes = 0;
  explicit ChannelResources(const GlobalResources &r,
                            Clock::time_point deadline)
      : key(r.key) {
    rows.resize(size_t(r.classes.size()) * r.layers.size() * r.ny);
    for (uint32_t wc = 0; wc < r.classes.size(); ++wc)
      for (uint32_t l = 0; l < r.layers.size(); ++l) {
        std::map<std::pair<int32_t, int32_t>, size_t> previous;
        for (uint32_t y = 0; y < r.ny; ++y) {
          require(Clock::now() < deadline,
                  "Channel resource construction deadline; no partial resource "
                  "published");
          auto &row = rows[(size_t(wc) * r.layers.size() + l) * r.ny + y];
          for (uint32_t x = 0; x + 1 < r.nx;) {
            if (r.owners[r.edge(wc, l, 0, y * r.nx + x)] != free_owner) {
              ++x;
              continue;
            }
            auto lo = x;
            while (x + 1 < r.nx &&
                   r.owners[r.edge(wc, l, 0, y * r.nx + x)] == free_owner)
              ++x;
            row.push_back({int32_t(lo), int32_t(x)});
            ++intervals;
          }
          std::map<std::pair<int32_t, int32_t>, size_t> current;
          for (auto span : row) {
            auto pair = std::pair{span.lo, span.hi};
            auto old = previous.find(pair);
            if (old != previous.end()) {
              regions[old->second].y2 = int32_t(y);
              current[pair] = old->second;
            } else {
              current[pair] = regions.size();
              regions.push_back(
                  {wc, l, span.lo, span.hi, int32_t(y), int32_t(y)});
            }
          }
          previous = std::move(current);
          if (y) {
            const auto &above =
                rows[(size_t(wc) * r.layers.size() + l) * r.ny + y - 1];
            size_t a = 0, b = 0;
            while (a < above.size() && b < row.size()) {
              if (std::max(above[a].lo, row[b].lo) <=
                  std::min(above[a].hi, row[b].hi))
                ++gates;
              if (above[a].hi < row[b].hi)
                ++a;
              else
                ++b;
            }
          }
        }
      }
    via_rows.resize(r.ny);
    for (uint32_t y = 0; y < r.ny; ++y)
      for (uint32_t x = 0; x < r.nx;) {
        if (r.owners[r.via(y * r.nx + x)] != free_owner) {
          ++x;
          continue;
        }
        auto lo = x;
        while (x < r.nx && r.owners[r.via(y * r.nx + x)] == free_owner)
          ++x;
        via_rows[y].push_back({int32_t(lo), int32_t(x - 1)});
      }
    bytes =
        rows.capacity() * sizeof(rows[0]) + regions.capacity() * sizeof(Region);
    for (const auto &row : rows)
      bytes += row.capacity() * sizeof(Span);
    bytes += via_rows.capacity() * sizeof(via_rows[0]);
    for (const auto &row : via_rows)
      bytes += row.capacity() * sizeof(Span);
  }
};
namespace channel {
using Span = ChannelResources::Span;
struct Port {
  uint32_t witness;
  std::vector<RoutePoint> path;
  uint32_t dependency = UINT32_MAX;
};
struct Result {
  std::vector<RoutePoint> path;
  uint64_t expansions = 0, labels = 0, access_tested = 0;
  uint32_t source_accesses = 0, target_accesses = 0, filtered_intervals = 0;
  uint64_t dominated = 0;
  uint32_t source_witness = UINT32_MAX, target_witness = UINT32_MAX;
  uint32_t source_dependency = UINT32_MAX;
  bool graph_reused = false;
  bool work_limited = false;
  double filtering_s = 0, access_s = 0, connectivity_s = 0, astar_s = 0,
         via_sites_s = 0;
  std::string outcome = "channel-disconnected";
};
// Intersection of a trace/via clearance capsule with one horizontal scan line.
// This projects the swept geometry, not its diagonal bounding box.
std::optional<std::pair<long double, long double>>
capsule_x(const pcbdc_copper &c, long double y, long double radius) {
  long double lo = std::numeric_limits<long double>::infinity(), hi = -lo;
  auto include = [&](long double x) {
    lo = std::min(lo, x);
    hi = std::max(hi, x);
  };
  for (auto p : std::array<pcbdc_point, 2>{{{c.x1, c.y1}, {c.x2, c.y2}}}) {
    auto dy = y - p.y;
    if (std::abs(dy) <= radius) {
      auto dx = std::sqrt(std::max((long double)0, radius * radius - dy * dy));
      include(p.x - dx);
      include(p.x + dx);
    }
  }
  long double dx = c.x2 - c.x1, dy = c.y2 - c.y1, length = std::hypot(dx, dy);
  if (length > 0)
    for (int side : {-1, 1}) {
      auto ax = c.x1 + side * radius * dy / length,
           ay = c.y1 - side * radius * dx / length;
      auto bx = c.x2 + side * radius * dy / length,
           by = c.y2 - side * radius * dx / length;
      if (ay != by && y >= std::min(ay, by) && y <= std::max(ay, by))
        include(ax + (bx - ax) * (y - ay) / (by - ay));
      else if (ay == by && std::abs(y - ay) < 1e-6L) {
        include(ax);
        include(bx);
      }
    }
  if (lo > hi)
    return std::nullopt;
  return std::pair{lo, hi};
}
// The cells each piece of copper blocks on each grid row, for a given width class. Results are
// cached under a key of the exact geometry and rules; when the cache is full, a projection is
// computed without being stored.
struct Footprints {
  struct Cut {
    uint32_t y;
    int32_t lo, hi;
  };
  struct Key {
    uint32_t wc, mode;
    pcbdc_copper c;
    bool operator==(const Key &v) const {
      return wc == v.wc && mode == v.mode &&
             std::tie(c.x1, c.y1, c.x2, c.y2, c.width_nm, c.drill_nm, c.net,
                      c.layers) == std::tie(v.c.x1, v.c.y1, v.c.x2, v.c.y2,
                                            v.c.width_nm, v.c.drill_nm, v.c.net,
                                            v.c.layers);
    }
  };
  struct KeyHash {
    size_t operator()(const Key &v) const {
      uint64_t value = 1469598103934665603ULL;
      for (auto item : {uint64_t(v.wc), uint64_t(v.mode), uint64_t(v.c.x1),
                        uint64_t(v.c.y1), uint64_t(v.c.x2), uint64_t(v.c.y2),
                        uint64_t(v.c.width_nm), uint64_t(v.c.drill_nm),
                        uint64_t(v.c.net), uint64_t(v.c.layers)}) {
        value ^= item;
        value *= 1099511628211ULL;
      }
      return size_t(value);
    }
  };
  const GlobalResources &r;
  const Database &db;
  std::unordered_map<Key, std::vector<Cut>, KeyHash> cache;
  std::vector<Cut> scratch;
  uint64_t hits = 0, misses = 0, stored_cuts = 0, uncached = 0;
  Footprints(const GlobalResources &resources, const Database &database)
      : r(resources), db(database) {}
  const std::vector<Cut> &project(pcbdc_copper c, uint32_t wc, uint32_t mode) {
    if (std::tie(c.x1, c.y1) > std::tie(c.x2, c.y2)) {
      std::swap(c.x1, c.x2);
      std::swap(c.y1, c.y2);
    }
    Key key{wc, mode, c};
    if (auto found = cache.find(key); found != cache.end()) {
      ++hits;
      return found->second;
    }
    ++misses;
    auto rules = db.design->rules();
    auto foreign = db.design->nets()->Get(uint32_t(c.net))->clearance_nm();
    long double reach = 0;
    if (mode == 0)
      reach = (long double)(r.classes[wc].width + c.width_nm) / 2 +
              std::max(r.classes[wc].clearance, foreign) + 2;
    if (mode == 1)
      reach = (long double)(rules->via_diameter_nm() + c.width_nm) / 2 +
              std::max(r.classes[wc].clearance, foreign) + 2;
    if (mode && c.drill_nm)
      reach = std::max(reach,
                       (long double)(rules->via_drill_nm() + c.drill_nm) / 2 +
                           std::max(rules->hole_clearance_nm(),
                                    rules->pad_hole_clearance_nm()) +
                           2);
    scratch.clear();
    if (reach) {
      auto lo = std::max<int64_t>(
               0, int64_t(std::floor((std::min(c.y1, c.y2) - reach - r.y0) /
                                     r.pitch))),
           hi = std::min<int64_t>(
               r.ny - 1, int64_t(std::ceil(
                             (std::max(c.y1, c.y2) + reach - r.y0) / r.pitch)));
      for (auto y = lo; y <= hi; ++y)
        if (auto extent = capsule_x(c, r.y0 + y * r.pitch, reach)) {
          auto a = int32_t(std::ceil((extent->first - r.x0) / r.pitch)),
               b = int32_t(std::floor((extent->second - r.x0) / r.pitch));
          if (a <= b)
            scratch.push_back({uint32_t(y), a, b});
        }
    }
    if (stored_cuts + scratch.size() > 8'000'000) {
      ++uncached;
      return scratch;
    }
    stored_cuts += scratch.size();
    return cache.emplace(key, std::move(scratch)).first->second;
  }
};
#include "channel_scene.hpp"
struct Query {
  struct Run {
    int32_t lo, hi, y;
    uint32_t layer, region = UINT32_MAX;
  };
  struct Gate {
    uint32_t run;
    int32_t lo, hi;
  };
  struct Region {
    int32_t lo, hi, y1, y2;
    uint32_t layer;
    std::vector<Gate> gates;
    std::vector<uint32_t> other_layers;
    bool layered = false;
  };
  struct Graph {
    bool ready = false, vias_ready = false, connected_ready = false;
    std::vector<std::vector<uint32_t>> rows;
    std::vector<Run> runs;
    std::vector<Region> regions;
    std::unordered_map<uint64_t, std::vector<uint32_t>> vertical_prefix;
    std::vector<std::vector<Span>> via_rows;
    std::vector<uint32_t> component;
  };
  struct Access {
    uint32_t run;
    int32_t x;
    std::vector<RoutePoint> path;
    double cost;
    uint32_t witness;
    uint32_t dependency = UINT32_MAX;
  };
  struct Label {
    uint32_t run;
    int32_t x;
    double cost;
    uint32_t parent;
    std::array<RoutePoint, 3> hop{};
    uint8_t hop_count = 0;
    bool active = true;
  };
  struct Queue {
    double estimate, cost;
    uint32_t label;
    bool operator<(const Queue &b) const {
      return std::tie(estimate, cost, label) >
             std::tie(b.estimate, b.cost, b.label);
    }
  };
  const Candidate &candidate;
  const GlobalResources &r;
  const ChannelResources &resources;
  PlanGeometry &geometry;
  Footprints &footprints;
  Scene &scene;
  uint32_t net, wc, allowed;
  Clock::time_point deadline;
  uint64_t budget;
  std::vector<std::vector<Span>> cuts;
  std::shared_ptr<Graph> graph;
  std::vector<std::vector<uint32_t>> &rows;
  std::vector<Run> &runs;
  std::vector<Region> &regions;
  std::vector<std::vector<uint32_t>> region_frontier;
  uint64_t dominated_labels = 0;
  std::unordered_map<uint64_t, std::vector<uint32_t>> &vertical_prefix;
  std::vector<std::vector<Span>> &via_rows;
  bool &vias_ready;
  std::vector<Access> starts, goals;
  std::vector<int32_t> goal_x, goal_y;
  std::vector<double> goal_field;
  std::vector<Label> labels;
  std::unordered_map<uint64_t, uint32_t> lookup;
  std::priority_queue<Queue> queue;
  std::unordered_map<uint32_t, bool> via_cache;
  Result result;
  static constexpr uint32_t absent = UINT32_MAX;
  Query(const Candidate &c, const GlobalResources &resource,
        const ChannelResources &channels, PlanGeometry &oracle,
        Scene &shared_scene, uint32_t n, Clock::time_point until, uint64_t work,
        std::shared_ptr<Graph> shared_graph = {})
      : candidate(c), r(resource), resources(channels), geometry(oracle),
        footprints(shared_scene.footprints), scene(shared_scene), net(n),
        wc(r.net_class[n]),
        allowed(c.db->design->nets()->Get(n)->allowed_layers()),
        deadline(until), budget(work),
        graph(shared_graph ? std::move(shared_graph)
                           : std::make_shared<Graph>()),
        rows(graph->rows), runs(graph->runs), regions(graph->regions),
        vertical_prefix(graph->vertical_prefix), via_rows(graph->via_rows),
        vias_ready(graph->vias_ready) {
    auto started = Clock::now();
    if (graph->ready) {
      result.graph_reused = true;
      result.filtered_intervals = uint32_t(runs.size());
      region_frontier.resize(regions.size());
      return;
    }
    rows.clear();
    runs.clear();
    regions.clear();
    cuts.resize(r.layers.size() * r.ny);
    rows.resize(cuts.size());
    for (uint32_t l = 0; l < r.layers.size(); ++l)
      if (allowed & (uint32_t(1) << r.layers[l]))
        for (uint32_t y = 0; y < r.ny; ++y) {
          if ((y & 63) == 0 && Clock::now() >= deadline)
            throw PlanGeometryStop();
          auto &blocked = cuts[l * r.ny + y];
          for (auto span : scene.trace(wc, l, y))
            if (span.owner != net)
              blocked.push_back({span.lo, span.hi});
          std::vector<Span> merged;
          for (auto cut : blocked) {
            if (!merged.empty() && cut.lo <= merged.back().hi + 1)
              merged.back().hi = std::max(merged.back().hi, cut.hi);
            else
              merged.push_back(cut);
          }
          const auto &free =
              resources.rows[(size_t(wc) * r.layers.size() + l) * r.ny + y];
          auto add = [&](int32_t lo, int32_t hi) {
            if (lo > hi)
              return;
            rows[l * r.ny + y].push_back(uint32_t(runs.size()));
            runs.push_back({lo, hi, int32_t(y), l});
          };
          size_t index = 0;
          for (auto span : free) {
            auto x = span.lo;
            while (index < merged.size() && merged[index].hi < x)
              ++index;
            for (auto j = index; j < merged.size() && merged[j].lo <= span.hi;
                 ++j) {
              auto cut = merged[j];
              if (cut.lo > x)
                add(x, std::min(span.hi, cut.lo - 1));
              x = std::max(x, cut.hi + 1);
              if (x > span.hi)
                break;
            }
            if (x <= span.hi)
              add(x, span.hi);
          }
        }
    result.filtered_intervals = uint32_t(runs.size());
    for (uint32_t l = 0; l < r.layers.size(); ++l)
      for (uint32_t y = 0; y < r.ny; ++y) {
        const auto &current = rows[l * r.ny + y];
        const std::vector<uint32_t> empty;
        const auto &previous = y ? rows[l * r.ny + y - 1] : empty;
        size_t old = 0;
        for (auto id : current) {
          auto &run = runs[id];
          while (old < previous.size() &&
                 std::tie(runs[previous[old]].lo, runs[previous[old]].hi) <
                     std::tie(run.lo, run.hi))
            ++old;
          if (old < previous.size() && runs[previous[old]].lo == run.lo &&
              runs[previous[old]].hi == run.hi) {
            run.region = runs[previous[old]].region;
            regions[run.region].y2 = int32_t(y);
          } else {
            run.region = uint32_t(regions.size());
            regions.push_back(
                {run.lo, run.hi, int32_t(y), int32_t(y), l, {}, {}, false});
          }
        }
      }
    for (uint32_t l = 0; l < r.layers.size(); ++l)
      for (uint32_t y = 1; y < r.ny; ++y) {
        const auto &above = rows[l * r.ny + y - 1], &below = rows[l * r.ny + y];
        size_t a = 0, b = 0;
        while (a < above.size() && b < below.size()) {
          const auto &u = runs[above[a]], &v = runs[below[b]];
          auto lo = std::max(u.lo, v.lo), hi = std::min(u.hi, v.hi);
          if (lo <= hi && u.region != v.region) {
            regions[u.region].gates.push_back({below[b], lo, hi});
            regions[v.region].gates.push_back({above[a], lo, hi});
          }
          if (u.hi < v.hi)
            ++a;
          else
            ++b;
        }
      }
    graph->ready = true;
    region_frontier.resize(regions.size());
    result.filtering_s =
        std::chrono::duration<double>(Clock::now() - started).count();
  }
  pcbdc_point point(int32_t x, int32_t y) const {
    return {r.x0 + int64_t(x) * r.pitch, r.y0 + int64_t(y) * r.pitch};
  }
  double path_cost(const std::vector<RoutePoint> &path) const {
    double cost = 0;
    for (size_t i = 1; i < path.size(); ++i) {
      auto a = path[i - 1], b = path[i];
      cost += a.layer != b.layer ? 2'000'000
                                 : std::hypot(double(a.point.x - b.point.x),
                                              double(a.point.y - b.point.y));
    }
    return cost;
  }
  std::vector<pcbdc_copper> copper(const std::vector<RoutePoint> &path) const {
    std::vector<pcbdc_copper> result;
    auto rules = candidate.db->design->rules();
    uint32_t full =
        candidate.db->design->layers()->size() == 32
            ? UINT32_MAX
            : (uint32_t(1) << candidate.db->design->layers()->size()) - 1;
    for (size_t i = 1; i < path.size(); ++i) {
      auto a = path[i - 1], b = path[i];
      bool via = a.layer != b.layer;
      if (!via && a.point.x == b.point.x && a.point.y == b.point.y)
        continue;
      result.push_back(
          {a.point.x, a.point.y, b.point.x, b.point.y,
           via ? rules->via_diameter_nm()
               : candidate.db->design->nets()->Get(net)->width_nm(),
           via ? rules->via_drill_nm() : 0, int32_t(net),
           via ? full : uint32_t(1) << a.layer});
    }
    return result;
  }
  void access(const std::vector<Port> &ports, bool source) {
    struct Trial {
      uint32_t run;
      int32_t x;
      size_t port;
      pcbdc_point bend;
      double cost;
    };
    std::vector<Trial> trials;
    for (size_t pi = 0; pi < ports.size(); ++pi) {
      const auto &port = ports[pi];
      auto at = port.path.back();
      auto layer = std::find(r.layers.begin(), r.layers.end(), at.layer);
      if (layer == r.layers.end())
        continue;
      auto l = uint32_t(layer - r.layers.begin());
      auto near = std::llround(double(at.point.y - r.y0) / r.pitch),
           xx = std::llround(double(at.point.x - r.x0) / r.pitch);
      auto halo = std::max<int64_t>(2, 3'000'000 / r.pitch);
      auto cost = path_cost(port.path);
      for (auto y = std::max<int64_t>(0, near - halo);
           y <= std::min<int64_t>(r.ny - 1, near + halo); ++y)
        for (auto id : rows[l * r.ny + size_t(y)]) {
          const auto &run = runs[id];
          auto x = std::clamp<int64_t>(xx, run.lo, run.hi);
          auto end = point(int32_t(x), int32_t(y));
          if (std::abs(end.x - at.point.x) + std::abs(end.y - at.point.y) >
              4'000'000)
            continue;
          for (auto bend :
               {pcbdc_point{at.point.x, end.y}, pcbdc_point{end.x, at.point.y}})
            trials.push_back({id, int32_t(x), pi, bend,
                              cost + double(std::abs(end.x - at.point.x) +
                                            std::abs(end.y - at.point.y))});
        }
    }
    auto greater = [](const auto &a, const auto &b) {
      return std::tie(a.cost, a.run, a.x, a.port, a.bend.x, a.bend.y) >
             std::tie(b.cost, b.run, b.x, b.port, b.bend.x, b.bend.y);
    };
    std::vector<std::vector<Trial>> per_layer(r.layers.size());
    for (auto trial : trials)
      per_layer[runs[trial.run].layer].push_back(trial);
    std::set<std::pair<uint32_t, int32_t>> found;
    std::vector<std::pair<Trial, Access>> accepted;
    for (uint32_t l = 0; l < per_layer.size(); ++l) {
      auto &heap = per_layer[l];
      std::make_heap(heap.begin(), heap.end(), greater);
      uint32_t count = 0;
      while (!heap.empty() && count < 12) {
        if (Clock::now() >= deadline)
          throw PlanGeometryStop();
        std::pop_heap(heap.begin(), heap.end(), greater);
        auto trial = heap.back();
        heap.pop_back();
        if (found.contains({trial.run, trial.x}))
          continue;
        auto path = ports[trial.port].path;
        path.push_back({trial.bend, r.layers[l]});
        path.push_back({point(trial.x, runs[trial.run].y), r.layers[l]});
        path = compact_path(path);
        ++result.access_tested;
        if (!geometry.legal(copper(path)))
          continue;
        found.insert({trial.run, trial.x});
        ++count;
        accepted.push_back({trial,
                            {trial.run, trial.x, std::move(path), trial.cost,
                             ports[trial.port].witness, ports[trial.port].dependency}});
      }
    }
    std::sort(accepted.begin(), accepted.end(),
              [&](const auto &a, const auto &b) {
                return greater(b.first, a.first);
              });
    auto &output = source ? starts : goals;
    for (auto &a : accepted)
      output.push_back(std::move(a.second));
  }
  void prune_accesses(std::vector<Access> &accesses) {
    std::vector<Access> retained;
    for (auto &a : accesses) {
      bool dominated = false;
      for (const auto &b : retained)
        if (runs[a.run].region == runs[b.run].region) {
          auto distance = double(
              (std::abs(a.x - b.x) + std::abs(runs[a.run].y - runs[b.run].y)) *
              r.pitch);
          if (b.cost + distance <= a.cost + 1e-6 &&
              !inside(runs[b.run], b.x, a.x, runs[a.run].y).empty()) {
            dominated = true;
            break;
          }
        }
      if (!dominated)
        retained.push_back(std::move(a));
    }
    accesses = std::move(retained);
  }
  size_t goal_index(uint32_t layer, uint32_t quadrant, int32_t x,
                    int32_t y) const {
    return ((size_t(layer) * 4 + quadrant) * goal_x.size() + size_t(x)) *
               goal_y.size() +
           size_t(y);
  }
  void build_goal_field() {
    if (goals.size() <= 8)
      return;
    for (const auto &goal : goals) {
      goal_x.push_back(goal.x);
      goal_y.push_back(runs[goal.run].y);
    }
    for (auto axis : {&goal_x, &goal_y}) {
      std::sort(axis->begin(), axis->end());
      axis->erase(std::unique(axis->begin(), axis->end()), axis->end());
    }
    goal_field.assign(r.layers.size() * 4 * goal_x.size() * goal_y.size(),
                      std::numeric_limits<double>::infinity());
    for (uint32_t layer = 0; layer < r.layers.size(); ++layer)
      for (uint32_t q = 0; q < 4; ++q) {
        int sx = q & 1 ? -1 : 1, sy = q & 2 ? -1 : 1;
        for (const auto &goal : goals) {
          auto x = int32_t(
                   std::lower_bound(goal_x.begin(), goal_x.end(), goal.x) -
                   goal_x.begin()),
               y = int32_t(std::lower_bound(goal_y.begin(), goal_y.end(),
                                            runs[goal.run].y) -
                           goal_y.begin());
          auto value =
              goal.cost + (runs[goal.run].layer != layer ? 2'000'000 : 0) -
              double((int64_t(sx) * goal.x + int64_t(sy) * runs[goal.run].y) *
                     r.pitch);
          auto &stored = goal_field[goal_index(layer, q, x, y)];
          stored = std::min(stored, value);
        }
        for (int32_t xi = 0; xi < int32_t(goal_x.size()); ++xi)
          for (int32_t yi = 0; yi < int32_t(goal_y.size()); ++yi) {
            auto x = sx > 0 ? xi : int32_t(goal_x.size()) - 1 - xi,
                 y = sy > 0 ? yi : int32_t(goal_y.size()) - 1 - yi;
            auto &value = goal_field[goal_index(layer, q, x, y)];
            auto px = x - sx, py = y - sy;
            if (px >= 0 && px < int32_t(goal_x.size()))
              value = std::min(value, goal_field[goal_index(layer, q, px, y)]);
            if (py >= 0 && py < int32_t(goal_y.size()))
              value = std::min(value, goal_field[goal_index(layer, q, x, py)]);
          }
      }
  }
  double heuristic_at(uint32_t layer, int32_t x, int32_t y) const {
    double best = std::numeric_limits<double>::infinity();
    if (goal_field.empty()) {
      for (const auto &goal : goals)
        best = std::min(
            best,
            double((std::abs(x - goal.x) + std::abs(y - runs[goal.run].y)) *
                   r.pitch) +
                (layer != runs[goal.run].layer ? 2'000'000 : 0) + goal.cost);
      return best;
    }
    int32_t xl = int32_t(std::upper_bound(goal_x.begin(), goal_x.end(), x) -
                         goal_x.begin()) -
                 1,
            xr = int32_t(std::lower_bound(goal_x.begin(), goal_x.end(), x) -
                         goal_x.begin());
    int32_t yl = int32_t(std::upper_bound(goal_y.begin(), goal_y.end(), y) -
                         goal_y.begin()) -
                 1,
            yr = int32_t(std::lower_bound(goal_y.begin(), goal_y.end(), y) -
                         goal_y.begin());
    for (uint32_t q = 0; q < 4; ++q) {
      auto xx = q & 1 ? xr : xl, yy = q & 2 ? yr : yl;
      if (xx < 0 || yy < 0 || xx >= int32_t(goal_x.size()) ||
          yy >= int32_t(goal_y.size()))
        continue;
      int sx = q & 1 ? -1 : 1, sy = q & 2 ? -1 : 1;
      best = std::min(
          best, goal_field[goal_index(layer, q, xx, yy)] +
                    double((int64_t(sx) * x + int64_t(sy) * y) * r.pitch));
    }
    return best;
  }
  double heuristic(uint32_t run, int32_t x) const {
    return heuristic_at(runs[run].layer, x, runs[run].y);
  }
  void relax(uint32_t run, int32_t x, double cost, uint32_t parent,
             const std::vector<RoutePoint> &hop = {}) {
    auto region = runs[run].region;
    auto &frontier = region_frontier[region];
    for (auto previous : frontier) {
      const auto &p = labels[previous];
      if (!p.active)
        continue;
      auto distance =
          double((std::abs(p.x - x) + std::abs(runs[p.run].y - runs[run].y)) *
                 r.pitch);
      if (p.cost + distance <= cost + 1e-6 &&
          !inside(runs[p.run], p.x, x, runs[run].y).empty()) {
        ++dominated_labels;
        return;
      }
    }
    for (auto previous : frontier) {
      auto &p = labels[previous];
      if (!p.active)
        continue;
      auto distance =
          double((std::abs(p.x - x) + std::abs(runs[p.run].y - runs[run].y)) *
                 r.pitch);
      if (cost + distance <= p.cost + 1e-6 &&
          !inside(runs[run], x, p.x, runs[p.run].y).empty())
        p.active = false;
    }
    frontier.erase(std::remove_if(frontier.begin(), frontier.end(),
                                  [&](auto id) { return !labels[id].active; }),
                   frontier.end());
    auto key = (uint64_t(run) << 32) | uint32_t(x);
    auto it = lookup.find(key);
    uint32_t id;
    if (it == lookup.end()) {
      if (labels.size() >= 1'000'000) {
        result.outcome = "channel-label-budget";
        result.work_limited = true;
        return;
      }
      id = uint32_t(labels.size());
      lookup.emplace(key, id);
      labels.push_back({run, x, cost, parent, {}, 0});
    } else {
      id = it->second;
      if (cost >= labels[id].cost - 1e-6)
        return;
      labels[id] = {run, x, cost, parent, {}, 0};
    }
    require(hop.size() <= 3, "Compressed channel hop size");
    labels[id].hop_count = uint8_t(hop.size());
    std::copy(hop.begin(), hop.end(), labels[id].hop.begin());
    frontier.push_back(id);
    queue.push({cost + heuristic(run, x), cost, id});
  }
  bool vertical(const Run &run, int32_t x, int32_t y) {
    auto key = (uint64_t(run.layer) << 32) | uint32_t(x);
    auto found = vertical_prefix.find(key);
    if (found == vertical_prefix.end()) {
      std::vector<uint32_t> prefix(r.ny);
      for (uint32_t row = 1; row < r.ny; ++row)
        prefix[row] =
            prefix[row - 1] +
            (r.owners[r.edge(wc, run.layer, 1,
                             (row - 1) * r.nx + uint32_t(x))] != free_owner);
      found = vertical_prefix.emplace(key, std::move(prefix)).first;
    }
    auto low = uint32_t(std::min(run.y, y)),
         high = uint32_t(std::max(run.y, y));
    if (found->second[high] != found->second[low])
      return false;
    auto a = point(x, run.y), b = point(x, y);
    return geometry.occupancy_legal(
        {a.x, a.y, b.x, b.y, candidate.db->design->nets()->Get(net)->width_nm(),
         0, int32_t(net), uint32_t(1) << r.layers[run.layer]});
  }
  uint32_t run_at(uint32_t region, int32_t y) const {
    const auto &g = regions[region];
    for (auto id : rows[g.layer * r.ny + uint32_t(y)])
      if (runs[id].region == region)
        return id;
    throw std::runtime_error("Compressed channel row missing");
  }
  bool horizontal(const Run &run, int32_t from, int32_t to, int32_t y) {
    auto a = point(from, y), b = point(to, y);
    return geometry.occupancy_legal(
        {a.x, a.y, b.x, b.y, candidate.db->design->nets()->Get(net)->width_nm(),
         0, int32_t(net), uint32_t(1) << r.layers[run.layer]});
  }
  std::vector<RoutePoint> inside(const Run &from, int32_t x, int32_t target_x,
                                 int32_t target_y) {
    if (horizontal(from, x, target_x, from.y) &&
        vertical(from, target_x, target_y))
      return {{{point(target_x, from.y)}, r.layers[from.layer]},
              {{point(target_x, target_y)}, r.layers[from.layer]}};
    if (vertical(from, x, target_y) && horizontal(from, x, target_x, target_y))
      return {{{point(x, target_y)}, r.layers[from.layer]},
              {{point(target_x, target_y)}, r.layers[from.layer]}};
    return {};
  }
  void build_vias() {
    if (vias_ready)
      return;
    vias_ready = true;
    via_rows.resize(r.ny);
    std::vector<std::vector<Span>> blocked(r.ny);
    for (auto id : scene.by_net[net]) {
      auto metal = scene.objects[id].copper;
      if (!metal.drill_nm)
        continue;
      for (auto cut : footprints.project(metal, wc, 2))
        blocked[cut.y].push_back({cut.lo, cut.hi});
    }
    for (uint32_t y = 0; y < r.ny; ++y) {
      auto &cuts = blocked[y];
      for (auto span : scene.via(wc, y))
        if (span.owner != net)
          cuts.push_back({span.lo, span.hi});
      std::sort(cuts.begin(), cuts.end(), [](auto a, auto b) {
        return std::tie(a.lo, a.hi) < std::tie(b.lo, b.hi);
      });
      std::vector<Span> merged;
      for (auto cut : cuts) {
        if (!merged.empty() && cut.lo <= merged.back().hi + 1)
          merged.back().hi = std::max(merged.back().hi, cut.hi);
        else
          merged.push_back(cut);
      }
      size_t at = 0;
      for (auto span : resources.via_rows[y]) {
        auto x = span.lo;
        while (at < merged.size() && merged[at].hi < x)
          ++at;
        for (auto j = at; j < merged.size() && merged[j].lo <= span.hi; ++j) {
          auto cut = merged[j];
          if (cut.lo > x)
            via_rows[y].push_back({x, std::min(span.hi, cut.lo - 1)});
          x = std::max(x, cut.hi + 1);
          if (x > span.hi)
            break;
        }
        if (x <= span.hi)
          via_rows[y].push_back({x, span.hi});
      }
    }
  }
  void layer_neighbors(uint32_t id) {
    auto &region = regions[id];
    if (region.layered)
      return;
    region.layered = true;
    std::set<uint32_t> seen;
    for (uint32_t l = 0; l < r.layers.size(); ++l)
      if (l != region.layer)
        for (int32_t y = region.y1; y <= region.y2; ++y)
          for (auto run_id : rows[l * r.ny + uint32_t(y)]) {
            const auto &run = runs[run_id];
            if (run.hi < region.lo)
              continue;
            if (run.lo > region.hi)
              break;
            seen.insert(run.region);
          }
    region.other_layers.assign(seen.begin(), seen.end());
  }
  std::vector<pcbdc_point> transition_sites(const Label &label, uint32_t to) {
    auto started = Clock::now();
    struct Timing {
      double &field;
      Clock::time_point started;
      ~Timing() {
        field += std::chrono::duration<double>(Clock::now() - started).count();
      }
    } timing{result.via_sites_s, started};
    build_vias();
    const auto &from = regions[runs[label.run].region], &target = regions[to];
    auto lo = std::max(from.lo, target.lo), hi = std::min(from.hi, target.hi),
         y1 = std::max(from.y1, target.y1), y2 = std::min(from.y2, target.y2);
    struct Site {
      double cost;
      int32_t x, y;
    };
    std::vector<Site> sites;
    for (auto y = y1; y <= y2; ++y)
      for (auto span : via_rows[uint32_t(y)]) {
        if (span.hi < lo)
          continue;
        if (span.lo > hi)
          break;
        auto a = std::max(lo, span.lo), b = std::min(hi, span.hi);
        std::vector<int32_t> xs{std::clamp(label.x, a, b), a, b};
        for (const auto &goal : goals)
          xs.push_back(std::clamp(goal.x, a, b));
        std::sort(xs.begin(), xs.end());
        xs.erase(std::unique(xs.begin(), xs.end()), xs.end());
        for (auto x : xs)
          sites.push_back({double((std::abs(x - label.x) +
                                   std::abs(y - runs[label.run].y)) *
                                  r.pitch) +
                               heuristic_at(target.layer, x, y),
                           x, y});
      }
    auto greater = [](const auto &a, const auto &b) {
      return std::tie(a.cost, a.x, a.y) > std::tie(b.cost, b.x, b.y);
    };
    std::make_heap(sites.begin(), sites.end(), greater);
    std::vector<pcbdc_point> result;
    while (!sites.empty()) {
      std::pop_heap(sites.begin(), sites.end(), greater);
      auto s = sites.back();
      sites.pop_back();
      if (via(s.x, s.y)) {
        result.push_back({s.x, s.y});
        if (result.size() == 4)
          break;
      }
    }
    return result;
  }
  bool via(int32_t x, int32_t y) {
    auto xy = uint32_t(y) * r.nx + uint32_t(x);
    if (auto found = via_cache.find(xy); found != via_cache.end())
      return found->second;
    if (!r.allowed(r.via(xy), net)) {
      via_cache[xy] = false;
      return false;
    }
    auto p = point(x, y);
    auto rules = candidate.db->design->rules();
    auto nl = candidate.db->design->layers()->size();
    uint32_t full = nl == 32 ? UINT32_MAX : (uint32_t(1) << nl) - 1;
    return via_cache[xy] = geometry.legal(
               {pcbdc_copper{p.x, p.y, p.x, p.y, rules->via_diameter_nm(),
                          rules->via_drill_nm(), int32_t(net), full}});
  }
  bool connected_accesses() {
    auto &component = graph->component;
    if (!graph->connected_ready) {
      component.resize(regions.size());
      std::iota(component.begin(), component.end(), 0);
    }
    auto root = [&](uint32_t v) {
      while (component[v] != v) {
        component[v] = component[component[v]];
        v = component[v];
      }
      return v;
    };
    auto join = [&](uint32_t a, uint32_t b) {
      a = root(a);
      b = root(b);
      if (a != b)
        component[b] = a;
    };
    if (!graph->connected_ready) {
      for (uint32_t i = 0; i < regions.size(); ++i)
        for (auto gate : regions[i].gates)
          join(i, runs[gate.run].region);
      uint32_t permitted = 0;
      for (auto l : r.layers)
        permitted += (allowed & (uint32_t(1) << l)) != 0;
      if (permitted > 1) {
        build_vias();
        for (uint32_t y = 0; y < r.ny; ++y)
          for (uint32_t l = 0; l < r.layers.size(); ++l)
            for (uint32_t m = 0; m < l; ++m) {
              const auto &first = rows[l * r.ny + y],
                         &second = rows[m * r.ny + y];
              size_t a = 0, b = 0, v = 0;
              while (a < first.size() && b < second.size()) {
                const auto &u = runs[first[a]], &w = runs[second[b]];
                auto lo = std::max(u.lo, w.lo), hi = std::min(u.hi, w.hi);
                while (v < via_rows[y].size() && via_rows[y][v].hi < lo)
                  ++v;
                if (lo <= hi && v < via_rows[y].size() &&
                    via_rows[y][v].lo <= hi)
                  join(u.region, w.region);
                if (u.hi < w.hi)
                  ++a;
                else
                  ++b;
              }
            }
      }
      graph->connected_ready = true;
    }
    std::set<uint32_t> target_roots;
    for (const auto &goal : goals)
      target_roots.insert(root(runs[goal.run].region));
    starts.erase(std::remove_if(starts.begin(), starts.end(),
                                [&](const auto &a) {
                                  return !target_roots.contains(
                                      root(runs[a.run].region));
                                }),
                 starts.end());
    if (starts.empty())
      return false;
    std::set<uint32_t> source_roots;
    for (const auto &a : starts)
      source_roots.insert(root(runs[a.run].region));
    goals.erase(std::remove_if(goals.begin(), goals.end(),
                               [&](const auto &a) {
                                 return !source_roots.contains(
                                     root(runs[a.run].region));
                               }),
                goals.end());
    return !goals.empty();
  }
  Result route(const std::vector<Port> &sources,
               const std::vector<Port> &targets) {
    auto started = Clock::now();
    access(sources, true);
    access(targets, false);
    prune_accesses(starts);
    prune_accesses(goals);
    result.access_s =
        std::chrono::duration<double>(Clock::now() - started).count();
    result.source_accesses = uint32_t(starts.size());
    result.target_accesses = uint32_t(goals.size());
    if (starts.empty() || goals.empty()) {
      result.outcome = "channel-access-deficit";
      return result;
    }
    started = Clock::now();
    if (!connected_accesses()) {
      result.connectivity_s =
          std::chrono::duration<double>(Clock::now() - started).count();
      result.outcome = "channel-resource-disconnected";
      return result;
    }
    result.connectivity_s =
        std::chrono::duration<double>(Clock::now() - started).count();
    started = Clock::now();
    build_goal_field();
    for (const auto &source : starts)
      relax(source.run, source.x, source.cost, absent);
    double incumbent = std::numeric_limits<double>::infinity();
    uint32_t end_label = absent, end_goal = absent;
    std::vector<RoutePoint> end_connector;
    while (!queue.empty()) {
      auto entry = queue.top();
      queue.pop();
      if (!labels[entry.label].active || entry.cost != labels[entry.label].cost)
        continue;
      if (entry.estimate >= incumbent)
        break;
      if (Clock::now() >= deadline)
        throw PlanGeometryStop();
      if (result.expansions++ >= budget) {
        result.outcome = "channel-expansion-budget";
        result.work_limited = true;
        break;
      }
      auto label = labels[entry.label];
      const auto run = runs[label.run];
      for (uint32_t i = 0; i < goals.size(); ++i)
        if (runs[goals[i].run].region == run.region) {
          auto connection =
              inside(run, label.x, goals[i].x, runs[goals[i].run].y);
          if (connection.empty())
            continue;
          auto cost = label.cost +
                      double((std::abs(goals[i].x - label.x) +
                              std::abs(runs[goals[i].run].y - run.y)) *
                             r.pitch) +
                      goals[i].cost;
          if (cost < incumbent) {
            incumbent = cost;
            end_label = entry.label;
            end_goal = i;
            end_connector = std::move(connection);
          }
        }
      if (label.cost + heuristic(label.run, label.x) >= incumbent - 1e-6)
        continue;
      int32_t aim = label.x;
      double nearest = std::numeric_limits<double>::infinity();
      for (const auto &goal : goals) {
        auto cost = double(std::abs(goal.x - label.x) +
                           std::abs(runs[goal.run].y - run.y));
        if (cost < nearest) {
          nearest = cost;
          aim = goal.x;
        }
      }
      for (auto gate : regions[run.region].gates) {
        const auto &next = runs[gate.run];
        auto lo = gate.lo, hi = gate.hi;
        std::array<int32_t, 5> xs{{std::clamp(label.x, lo, hi),
                                   std::clamp(aim, lo, hi), lo, hi,
                                   (lo + hi) / 2}};
        std::sort(xs.begin(), xs.end());
        for (size_t i = 0; i < xs.size(); ++i) {
          auto x = xs[i];
          if (i && x == xs[i - 1])
            continue;
          if (!horizontal(run, label.x, x, run.y) || !vertical(run, x, next.y))
            continue;
          std::vector<RoutePoint> hop{{point(x, run.y), r.layers[run.layer]},
                                      {point(x, next.y), r.layers[run.layer]}};
          relax(gate.run, x,
                label.cost +
                    double((std::abs(x - label.x) + std::abs(next.y - run.y)) *
                           r.pitch),
                entry.label, hop);
        }
      }
      layer_neighbors(run.region);
      for (auto neighbor : regions[run.region].other_layers)
        for (auto site : transition_sites(label, neighbor)) {
          auto x = int32_t(site.x), y = int32_t(site.y);
          auto hop = inside(run, label.x, x, y);
          if (hop.empty())
            continue;
          auto target = run_at(neighbor, y);
          hop.push_back({point(x, y), r.layers[runs[target].layer]});
          relax(target, x,
                label.cost +
                    double((std::abs(x - label.x) + std::abs(y - run.y)) *
                           r.pitch) +
                    2'000'000,
                entry.label, hop);
        }
    }
    result.astar_s =
        std::chrono::duration<double>(Clock::now() - started).count();
    result.labels = labels.size();
    result.dominated = dominated_labels;
    if (end_label == absent)
      return result;
    std::vector<uint32_t> chain;
    for (auto id = end_label; id != absent; id = labels[id].parent)
      chain.push_back(id);
    std::reverse(chain.begin(), chain.end());
    auto first = labels[chain.front()];
    auto start = std::find_if(starts.begin(), starts.end(), [&](auto &v) {
      return v.run == first.run && v.x == first.x &&
             std::abs(v.cost - first.cost) < 1e-3;
    });
    require(start != starts.end(), "Channel source predecessor lost");
    auto path = start->path;
    for (size_t i = 1; i < chain.size(); ++i) {
      const auto &label = labels[chain[i]];
      for (uint8_t j = 0; j < label.hop_count; ++j)
        path.push_back(label.hop[j]);
    }
    const auto &goal = goals[end_goal];
    for (auto p : end_connector)
      path.push_back(p);
    for (auto it = goal.path.rbegin(); it != goal.path.rend(); ++it)
      path.push_back(*it);
    path = compact_path(path);
    if (!geometry.legal(copper(path))) {
      result.outcome = "channel-exact-rejected";
      return result;
    }
    result.source_witness = start->witness;
    result.source_dependency = start->dependency;
    result.target_witness = goal.witness;
    result.path = std::move(path);
    result.outcome = result.work_limited ? "channel-incumbent-work-limit"
                                         : "channel-planned";
    return result;
  }
};
} // namespace channel
} // namespace pcbdc::native
