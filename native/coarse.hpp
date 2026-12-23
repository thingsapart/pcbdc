// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Coarse routing estimate used by placement: where would tracks go, and where is there no room.
// Included by joint.hpp (placement.cpp only). It needs no engine types: callers pass plain
// millimetre coordinates.
//
// The board is cut into square tiles. The capacity of a tile boundary is the number of lanes
// (track width + clearance) that cross it, summed over the routing layers and reduced by the pad
// copper in the tile. Each net is split by a Prim minimum spanning tree into two-pin
// connections; each connection takes the cheaper of its two L shapes under present plus history
// cost, and a few rip-up passes spread the load. Power nets demand their preferred width.
//
// The overflow it reports is feedback for placement only. It is not calibrated against detailed
// routing and must not be used to decide whether a board is routable or to rank results.
//
// Parts (all in CoarseRouter): build (grid, capacities, connections); cell_x, cell_y, walk, cost,
// apply (one connection on the grid); route (negotiation passes); json (summary).
#pragma once

#include <chrono>
#include <cmath>
#include <sstream>
#include <vector>

namespace pcbdc::native {

struct CoarseRouter {
  double tile = .6;  // tile size in mm; 1.5 mm tiles are too coarse to show any overflow
  int nx = 0, ny = 0;
  double x0 = 0, y0 = 0;
  std::vector<double> cap_h, cap_v, use_h, use_v, hist_h, hist_v;
  struct Connection {
    int ax, ay, bx, by;
    double demand;
    bool vertical_first = false;
  };
  std::vector<Connection> connections;
  double overflow = 0, max_ratio = 0, seconds = 0;
  uint32_t passes = 3, overflowed_edges = 0, hot_edges = 0;

  double &h(std::vector<double> &v, int x, int y) { return v[size_t(y) * size_t(nx) + size_t(x)]; }

  // pads: (x, y, half-width, half-height) in mm; nets: pad lists with lane demand.
  void build(double minx, double miny, double maxx, double maxy, int routing_layers,
             double lane_mm, const std::vector<std::array<double, 4>> &pads,
             const std::vector<std::pair<std::vector<std::pair<double, double>>, double>> &nets) {
    const auto started = std::chrono::steady_clock::now();
    x0 = minx;
    y0 = miny;
    nx = std::max(1, int(std::ceil((maxx - minx) / tile)));
    ny = std::max(1, int(std::ceil((maxy - miny) / tile)));
    const size_t n = size_t(nx) * size_t(ny);
    const double lanes = std::floor(tile / lane_mm) * routing_layers;
    cap_h.assign(n, lanes);
    cap_v.assign(n, lanes);
    use_h.assign(n, 0);
    use_v.assign(n, 0);
    hist_h.assign(n, 0);
    hist_v.assign(n, 0);
    // Pad copper blocks lanes on its layer; charge its footprint conservatively
    // against one layer's lanes per crossed tile.
    std::vector<double> blocked(n, 0);
    for (const auto &p : pads) {
      const int ax = cell_x(p[0] - p[2]), bx = cell_x(p[0] + p[2]), ay = cell_y(p[1] - p[3]),
                by = cell_y(p[1] + p[3]);
      for (int y = ay; y <= by; ++y)
        for (int x = ax; x <= bx; ++x)
          blocked[size_t(y) * size_t(nx) + size_t(x)] +=
              std::min(tile, 2 * p[2]) * std::min(tile, 2 * p[3]) / (tile * tile);
    }
    const double per_layer = std::floor(tile / lane_mm);
    for (size_t i = 0; i < n; ++i) {
      const double loss = std::min(1.0, blocked[i]) * per_layer;
      cap_h[i] = std::max(0.0, cap_h[i] - loss);
      cap_v[i] = std::max(0.0, cap_v[i] - loss);
    }
    connections.clear();
    for (const auto &[points, demand] : nets) {
      if (points.size() < 2)
        continue;
      // Prim MST over Manhattan distance.
      std::vector<double> best(points.size(), 1e300);
      std::vector<int> from(points.size(), -1);
      std::vector<uint8_t> done(points.size(), 0);
      best[0] = 0;
      for (size_t k = 0; k < points.size(); ++k) {
        size_t u = 0;
        double low = 1e301;
        for (size_t i = 0; i < points.size(); ++i)
          if (!done[i] && best[i] < low)
            low = best[i], u = i;
        done[u] = 1;
        if (from[u] >= 0)
          connections.push_back({cell_x(points[size_t(from[u])].first), cell_y(points[size_t(from[u])].second),
                                 cell_x(points[u].first), cell_y(points[u].second), demand});
        for (size_t i = 0; i < points.size(); ++i)
          if (!done[i]) {
            const double d = std::abs(points[i].first - points[u].first) +
                             std::abs(points[i].second - points[u].second);
            if (d < best[i])
              best[i] = d, from[i] = int(u);
          }
      }
    }
    route();
    seconds = std::chrono::duration<double>(std::chrono::steady_clock::now() - started).count();
  }
  int cell_x(double x) const { return std::clamp(int((x - x0) / tile), 0, nx - 1); }
  int cell_y(double y) const { return std::clamp(int((y - y0) / tile), 0, ny - 1); }

  template <typename F> void walk(const Connection &c, bool vertical_first, F f) {
    const int cx = vertical_first ? c.ax : c.bx, cy = vertical_first ? c.by : c.ay;
    // Leg 1: a -> corner, leg 2: corner -> b. Horizontal edges are charged on
    // the tile left of the crossing, vertical edges on the tile below it.
    auto horizontal = [&](int y, int xa, int xb) {
      for (int x = std::min(xa, xb); x < std::max(xa, xb); ++x) f(false, x, y);
    };
    auto vertical = [&](int x, int ya, int yb) {
      for (int y = std::min(ya, yb); y < std::max(ya, yb); ++y) f(true, x, y);
    };
    if (vertical_first) {
      vertical(c.ax, c.ay, cy);
      horizontal(cy, cx, c.bx);
    } else {
      horizontal(c.ay, c.ax, cx);
      vertical(cx, cy, c.by);
    }
  }
  double cost(const Connection &c, bool vertical_first) {
    double total = 0;
    walk(c, vertical_first, [&](bool v, int x, int y) {
      auto &use = h(v ? use_v : use_h, x, y);
      const double cap = h(v ? cap_v : cap_h, x, y),
                   hist = h(v ? hist_v : hist_h, x, y);
      const double over = std::max(0.0, use + c.demand - cap);
      total += 1 + hist + 4 * over;
    });
    return total;
  }
  void apply(const Connection &c, double sign) {
    walk(c, c.vertical_first, [&](bool v, int x, int y) { h(v ? use_v : use_h, x, y) += sign * c.demand; });
  }
  void route() {
    for (uint32_t pass = 0; pass < passes; ++pass) {
      for (auto &c : connections) {
        if (pass)
          apply(c, -1);
        c.vertical_first = cost(c, true) < cost(c, false);
        apply(c, 1);
      }
      for (size_t i = 0; i < use_h.size(); ++i) {
        hist_h[i] += std::max(0.0, use_h[i] - cap_h[i]);
        hist_v[i] += std::max(0.0, use_v[i] - cap_v[i]);
      }
    }
    overflow = max_ratio = 0;
    overflowed_edges = hot_edges = 0;
    for (size_t i = 0; i < use_h.size(); ++i)
      for (auto [use, cap] : {std::pair{use_h[i], cap_h[i]}, std::pair{use_v[i], cap_v[i]}}) {
        const double over = std::max(0.0, use - cap);
        overflow += over;
        overflowed_edges += over > 0;
        if (cap > 0)
          max_ratio = std::max(max_ratio, use / cap);
        hot_edges += use > .8 * cap && use > 0;
      }
  }
  std::string json() const {
    std::ostringstream out;
    out.precision(6);
    out << "{\"tile_mm\":" << tile << ",\"tiles\":[" << nx << "," << ny
        << "],\"connections\":" << connections.size() << ",\"passes\":" << passes
        << ",\"overflow_lanes\":" << overflow << ",\"overflowed_edges\":" << overflowed_edges
        << ",\"hot_edges\":" << hot_edges << ",\"max_use_ratio\":" << max_ratio << ",\"seconds\":" << seconds
        << ",\"scope\":\"Coarse lane-capacity estimate; uncalibrated feedback, not feasibility\"}";
    return out.str();
  }
};

} // namespace pcbdc::native
