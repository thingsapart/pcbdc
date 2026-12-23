// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// Raster estimate of filled planes: islands, and plane terminals that reach none
// (pcbdc_plane_islands).
//
// Not a standalone header. router.cpp includes it last of its six late includes, inside
// namespace pcbdc::native; it uses RouteState, the audited contact components and geometry.
//
// Each declared plane is rasterized at a fixed pitch: a cell is copper when its
// centre lies inside the outline, outside holes, at least (clearance +
// min_thickness/2) from foreign pads and copper on that layer, and (edge rule +
// min_thickness/2) from the board edge. Islands are flood-filled; terminals of
// the plane net (pads and vias with copper on the plane layer) are assigned to
// islands. This approximates KiCad's fill without thermal spokes or exact arc
// geometry: it is a fast estimate for use between steps, and the KiCad fill decides acceptance.
//
// Parts: plane_raster::Report; plane_raster::islands (per plane: rasterize, remove fill around
// foreign copper, flood-fill islands, assign terminals, write JSON).
namespace plane_raster {
constexpr int64_t pitch = 50'000;
struct Report {
  std::string json;
  uint32_t isolated = 0;
};
inline Report islands(const Candidate &c, double seconds) {
  using Clock = std::chrono::steady_clock;
  const auto started = Clock::now();
  const auto until = started + std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(seconds));
  const auto d = c.db->design;
  const auto rules = d->rules();
  Report report;
  std::ostringstream out;
  out << "{\"pitch_nm\":" << pitch << ",\"scope\":\"raster estimate; no thermal spokes; not acceptance\",\"planes\":[";
  if (!d->planes()) {
    out << "]}";
    report.json = out.str();
    return report;
  }
  int64_t bx1 = coordinate_limit, by1 = bx1, bx2 = -bx1, by2 = -bx1;
  for (auto p : *d->outline()->vertices()) {
    bx1 = std::min(bx1, p->x()); bx2 = std::max(bx2, p->x());
    by1 = std::min(by1, p->y()); by2 = std::max(by2, p->y());
  }
  const int64_t nx = (bx2 - bx1) / pitch + 2, ny = (by2 - by1) / pitch + 2;
  require(nx * ny <= 16'000'000, "Plane raster budget exceeded");
  const auto board = geo::loop(d->outline());
  std::vector<std::vector<geo::Point>> cutouts;
  for (auto h : *d->cutouts())
    cutouts.push_back(geo::loop(h));
  std::vector<SpatialIndex::PreparedPad> pads;
  for (size_t page = 0; page < c.pages.size(); ++page) {
    auto index = c.spatial(page);
    pads.insert(pads.end(), index->prepared.begin(), index->prepared.end());
  }
  const auto copper = c.routing ? c.routing->copper : std::vector<pcbdc_copper>{};
  bool first_plane = true;
  for (uint32_t z = 0; z < d->planes()->size(); ++z) {
    require(Clock::now() < until, "Plane raster deadline");
    const auto plane = d->planes()->Get(z);
    const uint32_t layer = plane->layer();
    const int32_t net = int32_t(plane->net());
    const uint32_t layer_bit = uint32_t(1) << layer;
    const geo::Real erosion = geo::Real(plane->min_thickness_nm()) / 2;
    const geo::Real clearance = geo::Real(plane->clearance_nm()) + erosion;
    const geo::Real edge = geo::Real(rules->edge_nm()) + erosion;
    std::vector<uint8_t> fill(size_t(nx * ny), 0);
    auto outline = geo::loop(plane->outline());
    std::vector<std::vector<geo::Point>> holes;
    for (auto h : *plane->holes())
      holes.push_back(geo::loop(h));
    auto cell_point = [&](int64_t ix, int64_t iy) {
      return geo::Point{geo::Real(bx1 + ix * pitch), geo::Real(by1 + iy * pitch)};
    };
    for (int64_t iy = 0; iy < ny; ++iy) {
      if ((iy & 31) == 0)
        require(Clock::now() < until, "Plane raster deadline");
      for (int64_t ix = 0; ix < nx; ++ix) {
        const auto p = cell_point(ix, iy);
        if (!geo::polygon_inside(p, outline) || !geo::polygon_inside(p, board))
          continue;
        bool blocked = false;
        for (const auto &h : holes)
          blocked |= geo::polygon_inside(p, h) || geo::polygon_distance(p, p, h) < geo::square(clearance);
        for (const auto &h : cutouts)
          if (!blocked)
            blocked |= geo::polygon_inside(p, h) || geo::polygon_distance(p, p, h) < geo::square(edge);
        if (!blocked)
          for (size_t e = 0; e < board.size() && !blocked; ++e)
            blocked = geo::point_segment(p, board[e], board[(e + 1) % board.size()]) < geo::square(edge);
        fill[size_t(iy * nx + ix)] = blocked ? 0 : 1;
      }
    }
    // Foreign pads and copper on this layer remove fill around them.
    auto paint = [&](geo::Real x1, geo::Real y1, geo::Real x2, geo::Real y2, auto &&test) {
      const int64_t ax = std::max<int64_t>(0, int64_t((x1 - bx1) / pitch) - 1), bxx = std::min<int64_t>(nx - 1, int64_t((x2 - bx1) / pitch) + 1);
      const int64_t ay = std::max<int64_t>(0, int64_t((y1 - by1) / pitch) - 1), byy = std::min<int64_t>(ny - 1, int64_t((y2 - by1) / pitch) + 1);
      for (int64_t iy = ay; iy <= byy; ++iy)
        for (int64_t ix = ax; ix <= bxx; ++ix) {
          auto &cell = fill[size_t(iy * nx + ix)];
          if (cell && test(cell_point(ix, iy)))
            cell = 0;
        }
    };
    for (uint32_t i = 0; i < pads.size(); ++i) {
      const auto &pad = pads[i];
      if (pad.net == net && !pad.nonplated)
        continue;
      if (!(pad.layers & layer_bit) && pad.drill_radius <= 0)
        continue;
      const geo::Real reach = std::max(pad.hx, pad.hy) + std::max(pad.drill_hx, pad.drill_hy) + clearance + 2;
      paint(pad.x - reach, pad.y - reach, pad.x + reach, pad.y + reach, [&](geo::Point p) {
        auto local = [&](geo::Point a, bool drill) {
          auto x = a.x - (drill ? pad.drill_x : pad.x), y = a.y - (drill ? pad.drill_y : pad.y);
          return geo::Point{pad.cs * x - pad.sn * y, pad.sn * x + pad.cs * y};
        };
        if ((pad.layers & layer_bit) &&
            geo::segment_rectangle(local(p, false), local(p, false), pad.hx - pad.corner, pad.hy - pad.corner) <
                geo::square(clearance + pad.corner))
          return true;
        if (pad.drill_radius > 0 &&
            geo::segment_rectangle(local(p, true), local(p, true), pad.drill_hx - pad.drill_radius, pad.drill_hy - pad.drill_radius) <
                geo::square(clearance + pad.drill_radius))
          return true;
        return false;
      });
    }
    for (const auto &m : copper) {
      if (m.net == net || !((m.layers & layer_bit) || m.drill_nm))
        continue;
      const geo::Real reach = geo::Real(std::max(m.width_nm, m.drill_nm)) / 2 + clearance + 2;
      const geo::Point a{geo::Real(m.x1), geo::Real(m.y1)}, b{geo::Real(m.x2), geo::Real(m.y2)};
      paint(std::min(a.x, b.x) - reach, std::min(a.y, b.y) - reach, std::max(a.x, b.x) + reach, std::max(a.y, b.y) + reach,
            [&](geo::Point p) { return geo::point_segment(p, a, b) < geo::square(reach - 2); });
    }
    // Islands by flood fill.
    std::vector<int32_t> label(size_t(nx * ny), -1);
    std::vector<int64_t> stack;
    int32_t islands = 0;
    for (int64_t start = 0; start < nx * ny; ++start) {
      if (!fill[size_t(start)] || label[size_t(start)] >= 0)
        continue;
      if ((islands & 63) == 0)
        require(Clock::now() < until, "Plane raster deadline");
      const int32_t id = islands++;
      stack.assign(1, start);
      label[size_t(start)] = id;
      while (!stack.empty()) {
        const auto at = stack.back();
        stack.pop_back();
        const int64_t ix = at % nx, iy = at / nx;
        for (auto [dx, dy] : {std::pair{1, 0}, std::pair{-1, 0}, std::pair{0, 1}, std::pair{0, -1}}) {
          const int64_t jx = ix + dx, jy = iy + dy;
          if (jx < 0 || jy < 0 || jx >= nx || jy >= ny)
            continue;
          const auto j = jy * nx + jx;
          if (fill[size_t(j)] && label[size_t(j)] < 0) {
            label[size_t(j)] = id;
            stack.push_back(j);
          }
        }
      }
    }
    // Terminals: plane-net pads with copper on this layer, and plane-net vias.
    std::map<int32_t, uint32_t> per_island;
    std::vector<std::pair<uint32_t, int32_t>> terminals; // pad id, island (-1 none)
    auto island_at = [&](geo::Real x, geo::Real y) {
      const int64_t ix = std::llround((x - bx1) / pitch), iy = std::llround((y - by1) / pitch);
      if (ix < 0 || iy < 0 || ix >= nx || iy >= ny)
        return int32_t(-1);
      // The terminal's own copper is fill; look at the cell and its ring.
      for (int64_t oy = -1; oy <= 1; ++oy)
        for (int64_t ox = -1; ox <= 1; ++ox) {
          const int64_t jx = ix + ox, jy = iy + oy;
          if (jx < 0 || jy < 0 || jx >= nx || jy >= ny)
            continue;
          if (label[size_t(jy * nx + jx)] >= 0)
            return label[size_t(jy * nx + jx)];
        }
      return int32_t(-1);
    };
    // An SMD terminal on another layer reaches the plane through whatever
    // exact copper component it belongs to (stub, via): use the audited
    // contact components and the islands their vias land on.
    const auto *components = routing_components(c);
    std::map<uint32_t, int32_t> root_island;
    if (components) {
      for (size_t i = 0; i < copper.size(); ++i) {
        const auto &m = copper[i];
        if (m.net != net || !m.drill_nm)
          continue;
        const auto island = island_at(geo::Real(m.x1), geo::Real(m.y1));
        if (island >= 0)
          root_island.emplace((*components)[pads.size() + i], island);
      }
    }
    for (uint32_t i = 0; i < pads.size(); ++i) {
      const auto &pad = pads[i];
      if (pad.net != net || pad.nonplated)
        continue;
      const bool on_layer = (pad.layers & layer_bit) || pad.drill_radius > 0;
      int32_t island = -1;
      if (on_layer)
        island = island_at(pad.x, pad.y);
      if (island < 0 && components) {
        auto found = root_island.find((*components)[i]);
        if (found != root_island.end())
          island = found->second;
      }
      if (on_layer && island >= 0 && components)
        root_island.emplace((*components)[i], island);
      terminals.push_back({i, island});
      if (island >= 0)
        ++per_island[island];
    }
    int32_t main_island = -1;
    uint32_t main_count = 0;
    for (auto [island, count] : per_island)
      if (count > main_count) {
        main_count = count;
        main_island = island;
      }
    uint32_t isolated = 0;
    std::vector<uint32_t> isolated_pads;
    for (auto [pad, island] : terminals)
      if (island < 0 || island != main_island) {
        ++isolated;
        if (isolated_pads.size() < 64)
          isolated_pads.push_back(pad);
      }
    report.isolated += isolated;
    out << (first_plane ? "" : ",") << "{\"name\":\"" << plane->name()->str() << "\",\"net\":" << net
        << ",\"layer\":" << layer << ",\"islands\":" << islands << ",\"islands_with_terminals\":" << per_island.size()
        << ",\"terminals\":" << terminals.size() << ",\"on_main_island\":" << main_count
        << ",\"isolated_terminals\":" << isolated << ",\"isolated_pads\":[";
    for (size_t k = 0; k < isolated_pads.size(); ++k)
      out << (k ? "," : "") << isolated_pads[k];
    out << "]}";
    first_plane = false;
  }
  out << "],\"seconds\":" << std::chrono::duration<double>(Clock::now() - started).count() << "}";
  report.json = out.str();
  return report;
}
} // namespace plane_raster
