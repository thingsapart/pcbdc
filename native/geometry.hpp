// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Floating-point plane geometry shared by placement, planning and routing.
//
// placement.cpp, global.cpp and router.cpp include this file first; it includes engine.hpp, so
// it brings the whole data model with it. Each translation unit gives the namespace a short
// alias (pg, gg, geo).
//
// Coordinates are long double nanometres. Every distance function returns the squared distance,
// to be compared with square(limit). The exact integer predicates on schema polygons (cross,
// intersects, inside) are separate and live in engine.hpp.
//
// Parts: Point and basic operations; point_segment, segment_distance, segment_rectangle;
// rotate, pad_frame and pad_intersects (pad-local frames); polygon_inside, polygon_distance;
// loop (a schema polygon, optionally moved by a pose).
#pragma once
#include "engine.hpp"

namespace pcbdc::native::geometry {
using Real = long double;
struct Point {
  Real x, y;
};
inline Point point(pcbdc_point p) { return {Real(p.x), Real(p.y)}; }
inline Real square(Real x) { return x * x; }
inline Real cross(Point a, Point b, Point c) {
  return (b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x);
}
inline Real point_segment(Point p, Point a, Point b) {
  const auto dx = b.x - a.x, dy = b.y - a.y, length = dx * dx + dy * dy;
  const auto t =
      length ? std::clamp(((p.x - a.x) * dx + (p.y - a.y) * dy) / length,
                          Real(0), Real(1))
             : 0;
  return square(p.x - a.x - t * dx) + square(p.y - a.y - t * dy);
}
inline Real segment_distance(Point a, Point b, Point c, Point d) {
  const auto ac = cross(a, b, c), ad = cross(a, b, d), ca = cross(c, d, a),
             cb = cross(c, d, b);
  if (((ac > 0 && ad < 0) || (ac < 0 && ad > 0)) &&
      ((ca > 0 && cb < 0) || (ca < 0 && cb > 0)))
    return 0;
  return std::min({point_segment(a, c, d), point_segment(b, c, d),
                   point_segment(c, a, b), point_segment(d, a, b)});
}
inline Real segment_rectangle(Point a, Point b, Real hx, Real hy) {
  auto in = [&](Point p) { return std::abs(p.x) <= hx && std::abs(p.y) <= hy; };
  if (in(a) || in(b))
    return 0;
  const std::array<Point, 4> p{{{-hx, -hy}, {hx, -hy}, {hx, hy}, {-hx, hy}}};
  Real result = std::numeric_limits<Real>::infinity();
  for (size_t i = 0; i < 4; ++i)
    result = std::min(result, segment_distance(a, b, p[i], p[(i + 1) % 4]));
  return result;
}
inline Point rotate(Point p, Real angle) {
  const auto [cs, sn] = rotation_basis(angle);
  return {cs * p.x + sn * p.y, -sn * p.x + cs * p.y};
}
inline Point pad_frame(const Candidate &candidate, uint32_t index, Point p) {
  auto pad = candidate.db->design->pads()->Get(index);
  auto origin = candidate.pad(index);
  auto at = candidate.pose(pad->component());
  const auto angle =
      Real(at.angle_udeg) +
      (at.bottom ? -Real(pad->angle_udeg()) : Real(pad->angle_udeg()));
  auto local = rotate({p.x - origin.x, p.y - origin.y}, -angle);
  return {local.x - pad->copper_offset()->x(),
          local.y - pad->copper_offset()->y() * (at.bottom ? -1 : 1)};
}
inline bool pad_intersects(const Candidate &candidate, uint32_t index, Point a,
                           Point b, Real radius, Real clearance) {
  auto owner = candidate.db->design->pads()->Get(index)->component();
  auto page = candidate.spatial(owner / page_size);
  const auto &pad = page->prepared[index - page->first_pad];
  require(pad.supported,
          "Routing unsupported for custom/trapezoid/chamfered pad geometry");
  auto local = [&](Point p) {
    auto x = p.x - pad.x, y = p.y - pad.y;
    return Point{pad.cs * x - pad.sn * y, pad.sn * x + pad.cs * y};
  };
  return segment_rectangle(local(a), local(b), pad.hx - pad.corner,
                           pad.hy - pad.corner) <
         square(radius + clearance + pad.corner + 2);
}
inline bool polygon_inside(Point p, const std::vector<Point> &polygon) {
  bool in = false;
  for (size_t i = 0; i < polygon.size(); ++i) {
    auto a = polygon[i], b = polygon[(i + 1) % polygon.size()];
    if (point_segment(p, a, b) < 1)
      return true;
    if ((a.y > p.y) != (b.y > p.y) &&
        p.x < (b.x - a.x) * (p.y - a.y) / (b.y - a.y) + a.x)
      in = !in;
  }
  return in;
}
inline Real polygon_distance(Point a, Point b,
                             const std::vector<Point> &polygon) {
  if (polygon_inside(a, polygon) || polygon_inside(b, polygon))
    return 0;
  Real distance = std::numeric_limits<Real>::infinity();
  for (size_t i = 0; i < polygon.size(); ++i)
    distance =
        std::min(distance, segment_distance(a, b, polygon[i],
                                            polygon[(i + 1) % polygon.size()]));
  return distance;
}
inline std::vector<Point> loop(const ir::Polygon *polygon,
                               const pcbdc_pose *pose = nullptr) {
  std::vector<Point> result;
  result.reserve(polygon->vertices()->size());
  for (auto p : *polygon->vertices()) {
    Point at{Real(p->x()), Real(p->y())};
    if (pose) {
      if (pose->bottom)
        at.y = -at.y;
      at = rotate(at, pose->angle_udeg);
      at.x += pose->x;
      at.y += pose->y;
    }
    result.push_back(at);
  }
  return result;
}
} // namespace pcbdc::native::geometry
