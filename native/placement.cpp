// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Translation unit 2 of 4: placement.
//
// Includes geometry.hpp (and with it engine.hpp), joint.hpp (the joint objective, which includes
// coarse.hpp) and profile.hpp at the top. clusters.hpp is included near the end, inside the body
// of PlacementEngine: it is a group of member functions and fields kept in a file of its own.
// Because member function bodies are compiled after the whole class, the methods here and the
// methods there may call each other freely.
//
// Parts, in order:
//   1. Courtyard geometry: triangulate, triangle_overlap, pad_rectangle, PlacementShape
//   2. PlacementEngine, the whole placer:
//        settings and halos (pinned, related, inflate, prepare_escape_halos, pair_margin)
//        constructor (shapes per rotation, ownership and partners)
//        legality (shapes_overlap ... legal, audit)
//        smooth placement (target, optimize_continuous)
//        legalization (legalize) and the basic entry point run
//        joint placement (in_domain_move, snap_to_grid, anneal, run_joint)
//        clusters and cells (clusters.hpp)
//        report
//   3. placement_valid, used by the planners and the router before they start
//   4. Exported functions: pcbdc_place, pcbdc_place_joint and its two variants,
//      pcbdc_joint_report, pcbdc_placement_report, pcbdc_placement_clusters
#include "geometry.hpp"
#include "joint.hpp"
#include "profile.hpp"
#include <cstdio>
#include <map>
#include <numeric>
#include <optional>
#include <random>

namespace pcbdc::native {
namespace pg = geometry;
using Triangle = std::array<pg::Point, 3>;
using Pad = SpatialIndex::PreparedPad;

// ---- Part 1: courtyard geometry ----
// Courtyards are polygons; they are cut into triangles once per rotation so that two parts can
// be tested for overlap, with a required margin, by triangle pairs.
std::vector<std::array<uint32_t, 3>> triangulate(const ir::Polygon *polygon) {
  auto vertices = polygon->vertices();
  std::vector<uint32_t> ids(vertices->size());
  std::iota(ids.begin(), ids.end(), 0);
  Wide area = 0;
  for (uint32_t i = 0; i < vertices->size(); ++i) {
    auto a = vertices->Get(i), b = vertices->Get((i + 1) % vertices->size());
    area += Wide(a->x()) * b->y() - Wide(a->y()) * b->x();
  }
  const auto orientation = sign(area);
  std::vector<std::array<uint32_t, 3>> result;
  while (ids.size() > 3) {
    bool found = false;
    for (size_t i = 0; i < ids.size(); ++i) {
      auto a = ids[(i + ids.size() - 1) % ids.size()], b = ids[i],
           c = ids[(i + 1) % ids.size()];
      auto turn =
          cross(*vertices->Get(a), *vertices->Get(b), *vertices->Get(c));
      if (turn == 0) {
        ids.erase(ids.begin() + static_cast<ptrdiff_t>(i));
        found = true;
        break;
      }
      if (sign(turn) != orientation)
        continue;
      bool occupied = false;
      for (auto p : ids) {
        if (p == a || p == b || p == c)
          continue;
        const auto v = vertices->Get(p);
        if (sign(cross(*vertices->Get(a), *vertices->Get(b), *v)) *
                    orientation >=
                0 &&
            sign(cross(*vertices->Get(b), *vertices->Get(c), *v)) *
                    orientation >=
                0 &&
            sign(cross(*vertices->Get(c), *vertices->Get(a), *v)) *
                    orientation >=
                0) {
          occupied = true;
          break;
        }
      }
      if (occupied)
        continue;
      result.push_back({a, b, c});
      ids.erase(ids.begin() + static_cast<ptrdiff_t>(i));
      found = true;
      break;
    }
    require(found, "Cannot triangulate courtyard without changing geometry");
  }
  require(ids.size() == 3, "Degenerate courtyard triangulation");
  result.push_back({ids[0], ids[1], ids[2]});
  return result;
}
pg::Point shifted(pg::Point p, const pcbdc_pose &at) {
  return {p.x + at.x, p.y + at.y};
}
bool triangle_overlap(const Triangle &a, const pcbdc_pose &ap, const Triangle &b,
                      const pcbdc_pose &bp, pg::Real margin_nm = 2) {
  for (unsigned owner = 0; owner < 2; ++owner) {
    const auto &triangle = owner ? a : b;
    for (unsigned e = 0; e < 3; ++e) {
      auto u = triangle[e], v = triangle[(e + 1) % 3];
      const pg::Point axis{u.y - v.y, v.x - u.x};
      auto lo_a = std::numeric_limits<pg::Real>::infinity(), hi_a = -lo_a,
           lo_b = lo_a, hi_b = -lo_a;
      for (unsigned i = 0; i < 3; ++i) {
        auto p = shifted(a[i], ap), q = shifted(b[i], bp);
        const auto pa = p.x * axis.x + p.y * axis.y,
                   pb = q.x * axis.x + q.y * axis.y;
        lo_a = std::min(lo_a, pa);
        hi_a = std::max(hi_a, pa);
        lo_b = std::min(lo_b, pb);
        hi_b = std::max(hi_b, pb);
      }
      const auto margin = margin_nm * std::hypot(axis.x, axis.y);
      // Courtyards may share an edge or vertex at zero required clearance.
      // Keep positive margins conservative (including exclusions/annealing).
      // Sub-millionth-nm slack only absorbs floating-point rotation roundoff;
      // even a 1 nm penetration must still fail.
      if (margin_nm == 0) {
        const auto roundoff = 1e-6L * std::hypot(axis.x, axis.y);
        if (hi_a <= lo_b + roundoff || hi_b <= lo_a + roundoff)
          return false;
      } else if (hi_a < lo_b - margin || hi_b < lo_a - margin)
        return false;
    }
  }
  return true;
}
std::vector<pg::Point> pad_rectangle(const Pad &p) {
  const auto hx = p.hx - p.corner, hy = p.hy - p.corner;
  std::vector<pg::Point> result;
  result.reserve(4);
  for (auto q :
       std::array<pg::Point, 4>{{{-hx, -hy}, {hx, -hy}, {hx, hy}, {-hx, hy}}})
    result.push_back(
        {p.x + p.cs * q.x + p.sn * q.y, p.y - p.sn * q.x + p.cs * q.y});
  return result;
}
pg::Real polygon_pair_distance(const std::vector<pg::Point> &a,
                               const std::vector<pg::Point> &b) {
  if (pg::polygon_inside(a[0], b) || pg::polygon_inside(b[0], a))
    return 0;
  auto distance = std::numeric_limits<pg::Real>::infinity();
  for (size_t i = 0; i < a.size(); ++i)
    for (size_t j = 0; j < b.size(); ++j)
      distance =
          std::min(distance, pg::segment_distance(a[i], a[(i + 1) % a.size()],
                                                  b[j], b[(j + 1) % b.size()]));
  return distance;
}
Pad translated(Pad p, const pcbdc_pose &at) {
  p.x += at.x;
  p.y += at.y;
  p.drill_x += at.x;
  p.drill_y += at.y;
  return p;
}
// One component at one rotation: courtyard contours and triangles, pads, bounding box.
struct PlacementShape {
  std::vector<std::vector<pg::Point>> contours;
  std::vector<Triangle> triangles;
  std::vector<Pad> pads;
  Bounds bounds;
  int32_t angle = 0;
};
// ---- Part 2: PlacementEngine ----
// One placement run on one candidate. The engine writes poses into the candidate it was given;
// the exported functions pass it a copy and decide afterwards whether to keep the result.
struct PlacementEngine {
  // ---- Settings and halos ----
  // State of the run, then the extra courtyard clearances ("halos") that keep room around parts:
  // for pin escapes, from caller feedback, from the routing estimate, and around cluster owners.
  // pair_margin() combines them into the clearance required between two given parts.
  Candidate &candidate;
  std::chrono::steady_clock::time_point start, deadline;
  uint64_t seed;
  std::vector<std::unordered_map<int32_t, PlacementShape>> variants;
  std::vector<uint8_t> placed;
  std::vector<uint32_t> hits;
  std::vector<pg::Point> outer;
  std::vector<std::vector<pg::Point>> cutouts;
  std::unordered_set<uint64_t> overlaps;
  std::vector<uint8_t> reference_nets;
  decltype(Candidate::db) database; // the design, kept alive for the report (see rejected_by_part_json)
  uint64_t tested = 0, rejected_geometry = 0;
  std::string failure;
  // Promotion (2026-11-29): a part that found no legal pose goes to the front of its pass in the next round
  // of the same start, with the free reference of any relative rule it follows just before it, so the
  // greedy order cannot strand a small, distance-bound part behind larger parts that took its room.
  std::vector<uint32_t> promoted;
  uint32_t failed_part = UINT32_MAX;
  uint32_t promotion_rounds = 0;
  static constexpr uint32_t max_promotions = 8;
  // Shove (2026-11-29): a part with no legal pose may lift up to max_lift free parts that stand in one of its
  // poses, take that pose, and queue them to be placed again in the same pass (local pressure instead of a
  // failed start). Fixed parts, cells and their members are never lifted; each part is lifted at most
  // max_lifted times and a legalization shoves at most max_shoves times, so it cannot cycle.
  static constexpr uint32_t max_shoves = 64, max_lift = 3, max_lifted = 3, shove_poses = 4000;
  uint32_t shoves = 0;
  std::vector<uint8_t> lifts;
  std::vector<pg::Point> continuous;
  uint32_t smooth_steps = 0, group_steps = 0, orientation_proposals = 0;
  double smooth_before = 0, smooth_after = 0, smooth_s = 0;
  size_t functional_groups = 0;
  uint32_t legalizer_attempts = 0;
  // Profile (2026-11-29): where a placement's time goes; reported under "profile".
  struct Span {
    double &total;
    uint64_t &calls;
    std::chrono::steady_clock::time_point t0 = std::chrono::steady_clock::now();
    Span(double &t, uint64_t &c) : total(t), calls(c) {}
    Span(const Span &) = delete;
    ~Span() { total += std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count(); ++calls; }
  };
  double legalize_s = 0, owner_cell_s = 0, shove_s = 0, anneal_s = 0, continuous_s = 0;
  // legal_pose stages (seconds, calls): relative rules, board/halo, exclusions, part overlap, holes, pad clearance
  double lp_s[6] = {0, 0, 0, 0, 0, 0};
  uint64_t lp_n[6] = {0, 0, 0, 0, 0, 0};
  uint64_t legalize_calls = 0, owner_cell_calls = 0, shove_calls = 0, anneal_calls = 0, continuous_calls = 0,
           promotions_total = 0, shoves_total = 0;
  bool used_continuous_targets = false;
  // Annealing places at 1 um resolution; KiCad's courtyard polygons differ from
  // ours by its arc approximation, so annealed poses keep a 20 um margin.
  pg::Real courtyard_margin_nm = 0;
  std::vector<JointBoost> boosts;
  // During annealing, parts keep this courtyard gap to devices with >= 8 pads, so that packing
  // cannot use up the room their pins need to escape.
  pg::Real escape_halo_nm = 0;
  // escape_scale_pct > 0 scales each >= 8-pad device's halo by its perimeter pin density:
  // 0.4 mm x clamp(1.27 mm / perimeter pitch, 1, 4) x pct/100, at most 2 mm. A 0.45 mm-pitch
  // QFN-28 gets about 0.8 mm at 100%; a SOIC-16 keeps 0.4 mm. 0 keeps one fixed halo for all.
  uint32_t escape_scale_pct = 0;
  // Extra halo per component (nm) supplied by the caller, typically where routing left open
  // connections near the part. Applies to parts of any size; the larger of this and the above.
  std::vector<pg::Real> extra_halo;
  std::vector<pg::Real> hard_halo;
  // Parts held at their current pose for this call (scoped re-placement): treated like
  // authored Fixed parts by the optimizer, the legalizer, the anneal and the grid snap.
  std::vector<uint8_t> frozen;
  bool pinned(uint32_t i) const {
    return candidate.db->design->components()->Get(i)->domain()->kind() == ir::DomainKind::Fixed ||
           (!frozen.empty() && frozen[i]);
  }
  std::vector<pg::Real> component_halo;
  // With option PASSIVE_LEVERS: ownership declared in the board keeps a device's own support
  // passives (and their siblings) out of its escape halo, and partner relationships give the
  // legalizer the specific pin a passive serves as its target, instead of the centre of a rail.
  std::vector<uint32_t> owner_of;
  struct Partner {
    uint32_t other;
    std::vector<uint32_t> own, pads;
  };
  std::vector<std::vector<Partner>> partners;
  std::vector<uint8_t> authored_partner; // part has an authored pin-distance partner (exact pin)
  bool related(uint32_t a, uint32_t b) const {
    if (owner_of.empty())
      return false;
    return owner_of[a] == b || owner_of[b] == a ||
           (owner_of[a] != UINT32_MAX && owner_of[a] == owner_of[b]);
  }
  // Routability inflation (as in the RePlAce placer): at 20/40/60%
  // of the anneal move budget, the coarse lane router (coarse.hpp) runs at the
  // current poses; each part's halo grows by 0.6 mm x pct/100 per unit of
  // overflow (use/cap - 1) in the worst tile within one tile of its pads, at
  // most 1.5 mm. Inflation never shrinks. The coarse estimate is not calibrated against
  // detailed routing, so the mode is optional (inflation_pct = 0 turns it off).
  uint32_t inflation_pct = 0, inflation_updates = 0, inflated_parts = 0;
  double route_demand = 0, demand_first_overflow = -1;
  double bin_density = 0, bin_target = .7, bin_cost_initial = -1;
  uint32_t demand_updates = 0;
  double inflation_first_overflow = -1, inflation_last_overflow = -1,
         inflation_max_ratio = 0;
  void inflate(const JointEvaluator &ev) {
    const auto router = ev.coarse();
    if (inflation_first_overflow < 0)
      inflation_first_overflow = router.overflow;
    inflation_last_overflow = router.overflow;
    const int nx = router.nx, ny = router.ny;
    std::vector<double> ratio(size_t(nx) * size_t(ny), 0);
    for (size_t i = 0; i < ratio.size(); ++i)
      for (auto [use, cap] : {std::pair{router.use_h[i], router.cap_h[i]},
                              std::pair{router.use_v[i], router.cap_v[i]}})
        ratio[i] = std::max(ratio[i], cap > 0 ? use / cap : use > 0 ? 2.0 : 0.0);
    const auto d = candidate.db->design;
    const auto parts = d->components()->size();
    if (extra_halo.empty())
      extra_halo.assign(parts, 0);
    inflated_parts = 0;
    for (uint32_t i = 0; i < parts; ++i) {
      const auto c = d->components()->Get(i);
      double worst = 0;
      for (uint32_t p = c->first_pad(); p < c->first_pad() + c->pad_count(); ++p) {
        const int tx = router.cell_x(ev.px[p]), ty = router.cell_y(ev.py[p]);
        for (int y = std::max(0, ty - 1); y <= std::min(ny - 1, ty + 1); ++y)
          for (int x = std::max(0, tx - 1); x <= std::min(nx - 1, tx + 1); ++x)
            worst = std::max(worst, ratio[size_t(y) * size_t(nx) + size_t(x)]);
      }
      inflation_max_ratio = std::max(inflation_max_ratio, worst);
      const pg::Real extra = std::min(
          1'500'000.0, 600'000.0 * inflation_pct / 100.0 * std::max(0.0, worst - 1.0));
      extra_halo[i] = std::max(extra_halo[i], extra);
      inflated_parts += extra_halo[i] > 0;
    }
    ++inflation_updates;
    prepare_escape_halos();
  }
  bool per_component_halo() const {
    return escape_scale_pct || !extra_halo.empty();
  }
  void prepare_escape_halos() {
    const auto d = candidate.db->design;
    component_halo.assign(d->components()->size(), 0);
    for (uint32_t i = 0; i < d->components()->size(); ++i)
      if (escape_scale_pct || d->components()->Get(i)->pad_count() >= 8)
        component_halo[i] = escape_halo_nm;
    for (size_t i = 0; i < extra_halo.size(); ++i)
      component_halo[i] = std::max(component_halo[i], extra_halo[i]);
    if (!escape_scale_pct)
      return;
    for (uint32_t i = 0; i < d->components()->size(); ++i) {
      const auto c = d->components()->Get(i);
      if (c->pad_count() < 8)
        continue;
      double lo_x = 1e18, lo_y = 1e18, hi_x = -1e18, hi_y = -1e18;
      for (uint32_t p = c->first_pad(); p < c->first_pad() + c->pad_count(); ++p) {
        const auto pad = d->pads()->Get(p);
        const double x = pad->local()->x(), y = pad->local()->y(),
                     hx = pad->size()->x() / 2.0, hy = pad->size()->y() / 2.0;
        lo_x = std::min(lo_x, x - hx), hi_x = std::max(hi_x, x + hx);
        lo_y = std::min(lo_y, y - hy), hi_y = std::max(hi_y, y + hy);
      }
      const double perimeter = 2 * ((hi_x - lo_x) + (hi_y - lo_y));
      if (!(perimeter > 0))
        continue;
      const double pitch = perimeter / c->pad_count();
      const double factor = std::clamp(1'270'000.0 / pitch, 1.0, 4.0);
      component_halo[i] = std::max(
          component_halo[i],
          std::min<pg::Real>(2'000'000, escape_halo_nm * factor *
                                            escape_scale_pct / 100.0));
    }
  }
  pg::Real pair_margin(uint32_t a, uint32_t b) const {
    // Inside one cell the geometry is authored: the owner's halos and the anneal margin do not apply.
    if (same_cell(a, b))
      return 0;
    const auto minimum=hard_halo.empty()?courtyard_margin_nm:
        std::max({courtyard_margin_nm,hard_halo[a],hard_halo[b]});
    // While legalizing with clusters, an owner's slot ring is reserved against
    // unrelated parts so its passives can attach beside their pins. The cell of a
    // fixed owner is authored board geometry and is not subject to a neighbour's reserve.
    // Two parts that are both held (authored fixed, or frozen in a scoped re-placement) keep what they have.
    if (reserve_rings && !related(a, b) && !fixed_cell_member(a) && !fixed_cell_member(b) && !(pinned(a) && pinned(b)) &&
        (cluster_owner_with_members(a) || cluster_owner_with_members(b)))
      return std::max(minimum, pg::Real(std::max(cluster_owner_with_members(a) ? owner_ring(a) : 0, cluster_owner_with_members(b) ? owner_ring(b) : 0)));
    // Siblings (passives of one owner) pack at courtyard contact. An owner and
    // its own passive keep only the owner's escape ring, never the passive's.
    if (related(a, b)) {
      const auto owner = owner_of[a] == b ? b : owner_of[b] == a ? a : UINT32_MAX;
      if (owner == UINT32_MAX || escape_halo_nm <= 0)
        return minimum;
      // The cluster slot gap already reserves the owner's escape ring plus a
      // lane; a larger per-part halo must not make the legalized slots illegal.
      const pg::Real cap = clustering ? pg::Real(cluster_gap_nm) : pg::Real(1e18);
      if (per_component_halo() && !component_halo.empty())
        return std::max(minimum, std::min(component_halo[owner], cap));
      return candidate.db->design->components()->Get(owner)->pad_count() >= 8
                 ? std::max(minimum, std::min(escape_halo_nm, cap))
                 : minimum;
    }
    if (escape_halo_nm > 0 && per_component_halo() && !component_halo.empty())
      return std::max({minimum, component_halo[a], component_halo[b]});
    if (escape_halo_nm > 0 && (candidate.db->design->components()->Get(a)->pad_count() >= 8 ||
                               candidate.db->design->components()->Get(b)->pad_count() >= 8))
      return std::max(minimum, escape_halo_nm);
    return minimum;
  }
  static uint64_t pair(uint32_t a, uint32_t b) {
    if (a > b)
      std::swap(a, b);
    return (uint64_t(a) << 32) | b;
  }
  // ---- Constructor ----
  // Prepares a PlacementShape for every component and allowed rotation, reads declared overlaps
  // and reference nets, derives ownership and partners, and builds the clusters (init_clusters).
  explicit PlacementEngine(Candidate &c, double seconds, uint64_t random_seed)
      : candidate(c), start(std::chrono::steady_clock::now()),
        seed(random_seed), variants(c.db->design->components()->size()),
        placed(variants.size()), hits(c.db->design->pads()->size()),
        reference_nets(c.db->design->nets()->size()) {
    database = c.db;
    rejected_by.assign(variants.size(), 0);
    require(seconds > 0 && std::isfinite(seconds) && seconds <= 3600,
            "Invalid placement deadline");
    deadline =
        start + std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                    std::chrono::duration<double>(seconds));
    outer = pg::loop(c.db->design->outline());
    for (auto hole : *c.db->design->cutouts())
      cutouts.push_back(pg::loop(hole));
    if (auto allowed = c.db->design->allowed_overlaps())
      for (auto rule : *allowed) {
        require(rule->a() < variants.size() && rule->b() < variants.size() &&
                    rule->a() != rule->b(),
                "Invalid overlap exception");
        overlaps.insert(pair(rule->a(), rule->b()));
      }
    for (auto layer : *c.db->design->layers())
      if (layer->reference_net() >= 0)
        reference_nets[static_cast<size_t>(layer->reference_net())] = 1;
    // Only with option PASSIVE_LEVERS=1; otherwise owner_of and partners stay empty and every
    // use of them below does nothing.
    if (passive_levers()) {
      owner_of.assign(variants.size(), UINT32_MAX);
      partners.resize(variants.size());
    }
    if (auto list = c.db->design->ownership(); list && passive_levers())
      for (auto o : *list)
        owner_of[o->member()] = o->owner();
    if (auto list = c.db->design->relationships(); list && passive_levers())
      for (auto r : *list) {
        if (!r->b() || r->a()->component() < 0 || r->b()->component() < 0 ||
            r->a()->component() == r->b()->component())
          continue;
        const auto kind = r->kind()->str();
        // Authored pin distances (Board.decouple / pin_proximity) run IC pin -> passive pin.
        // The passive needs that exact pin as its partner too: without it a capacitor on a
        // shared rail has no partner at all and never joins its IC's cluster, and others are
        // anchored on the average of a set of pins.
        if ((kind == "decouples" || kind == "current_loop" || kind == "protects") && r->rule() && r->rule()->str() == "authored") { // protects: a fuse or ESD array at its port
          const auto ic = uint32_t(r->a()->component()), part = uint32_t(r->b()->component());
          if (c.db->design->components()->Get(part)->pad_count() <= 4 &&
              c.db->design->components()->Get(ic)->pad_count() > c.db->design->components()->Get(part)->pad_count() &&
              (owner_of[part] == UINT32_MAX || owner_of[part] == ic)) {
            owner_of[part] = ic;
            partners[part].insert(partners[part].begin(),
                                  {ic, {r->b()->pads()->begin(), r->b()->pads()->end()},
                                   {r->a()->pads()->begin(), r->a()->pads()->end()}});
            authored_partner.resize(variants.size(), 0);
            authored_partner[part] = 1;
            continue;
          }
        }
        if (kind != "decouples" && kind != "support" && kind != "protects" &&
            kind != "terminates" && kind != "timing")
          continue;
        // Most declared local-support relationships name a partner without a matching ownership
        // entry in the board. A small part rides with that partner.
        const auto a = uint32_t(r->a()->component());
        if (owner_of[a] == UINT32_MAX &&
            c.db->design->components()->Get(a)->pad_count() <= 4)
          owner_of[a] = uint32_t(r->b()->component());
        partners[uint32_t(r->a()->component())].push_back(
            {uint32_t(r->b()->component()),
             {r->a()->pads()->begin(), r->a()->pads()->end()},
             {r->b()->pads()->begin(), r->b()->pads()->end()}});
      }
    for (uint32_t i = 0; i < variants.size(); ++i) {
      auto component = c.db->design->components()->Get(i);
      require(component->courtyard()->size() > 0,
              "Placement requires an explicit courtyard");
      require(component->overhang_nm() >= 0 &&
                  component->overhang_nm() <= coordinate_limit,
              "Invalid component overhang");
      for (auto a : *component->domain()->rotations_udeg()) {
        clock();
        PlacementShape shape;
        shape.angle = a;
        const pcbdc_pose at{0,
                         0,
                         a,
                         static_cast<uint8_t>(component->pose()->bottom()),
                         {0, 0, 0}};
        for (auto contour : *component->courtyard()) {
          auto p = pg::loop(contour, &at);
          for (auto q : p)
            shape.bounds.merge({static_cast<int64_t>(std::floor(q.x)),
                                static_cast<int64_t>(std::floor(q.y)),
                                static_cast<int64_t>(std::ceil(q.x)),
                                static_cast<int64_t>(std::ceil(q.y))});
          for (auto triangle : triangulate(contour))
            shape.triangles.push_back(
                {p[triangle[0]], p[triangle[1]], p[triangle[2]]});
          shape.contours.push_back(std::move(p));
        }
        const auto old_pose = c.pose(i);
        const auto delta = pg::Real(a) - old_pose.angle_udeg;
        const auto [cs, sn] = rotation_basis(delta);
        auto page = c.spatial(i / page_size);
        for (uint32_t j = component->first_pad();
             j < component->first_pad() + component->pad_count(); ++j) {
          auto p = page->prepared[j - page->first_pad];
          require(p.supported,
                  "Placement unsupported for pad primitive/offset");
          auto xy = pg::rotate({p.x - old_pose.x, p.y - old_pose.y}, delta),
               drill = pg::rotate(
                   {p.drill_x - old_pose.x, p.drill_y - old_pose.y}, delta);
          p.x = xy.x;
          p.y = xy.y;
          p.drill_x = drill.x;
          p.drill_y = drill.y;
          const auto old_cs = p.cs;
          p.cs = cs * p.cs - sn * p.sn;
          p.sn = sn * old_cs + cs * p.sn;
          shape.pads.push_back(p);
        }
        variants[i].emplace(a, std::move(shape));
      }
    }
    init_clusters();
  }
  // ---- Legality ----
  // Exact tests of one part at one pose against the parts already placed: courtyard overlap
  // with the required margin, drilled holes, the board outline and cutouts, keep-out areas,
  // relative rules. legal() is the single predicate every later step uses; audit() applies it
  // to all parts.
  void clock() {
    if (std::chrono::steady_clock::now() >= deadline)
      throw std::runtime_error("placement-deadline");
  }
  const PlacementShape &current(uint32_t component) const {
    return variants[component].at(candidate.pose(component).angle_udeg);
  }
  static bool bounds_meet(const Bounds &a, const pcbdc_pose &ap, const Bounds &b,
                          const pcbdc_pose &bp) {
    return a.x1 + ap.x <= b.x2 + bp.x && b.x1 + bp.x <= a.x2 + ap.x &&
           a.y1 + ap.y <= b.y2 + bp.y && b.y1 + bp.y <= a.y2 + ap.y;
  }
  bool shapes_overlap(const PlacementShape &a, const pcbdc_pose &ap,
                      const PlacementShape &b, const pcbdc_pose &bp,
                      pg::Real margin) const {
    const int64_t m = int64_t(margin);
    Bounds grown{a.bounds.x1 - m, a.bounds.y1 - m, a.bounds.x2 + m, a.bounds.y2 + m};
    if (!bounds_meet(grown, ap, b.bounds, bp))
      return false;
    for (const auto &x : a.triangles)
      for (const auto &y : b.triangles)
        if (triangle_overlap(x, ap, y, bp, margin))
          return true;
    return false;
  }
  bool pth_overlap(const PlacementShape &shape, const pcbdc_pose &pose,
                   const Pad &pad) const {
    const auto r = std::hypot(pad.hx, pad.hy) + 2;
    if (pad.x + r < shape.bounds.x1 + pose.x ||
        pad.x - r > shape.bounds.x2 + pose.x ||
        pad.y + r < shape.bounds.y1 + pose.y ||
        pad.y - r > shape.bounds.y2 + pose.y)
      return false;
    auto rectangle = pad_rectangle(pad);
    std::vector<pg::Point> triangle(3);
    for (const auto &t : shape.triangles) {
      for (size_t i = 0; i < 3; ++i)
        triangle[i] = shifted(t[i], pose);
      if (polygon_pair_distance(rectangle, triangle) <
          pg::square(pad.corner + 2))
        return true;
    }
    return false;
  }
  bool inside_board(const PlacementShape &shape, const pcbdc_pose &pose,
                    int64_t overhang) {
    for (const auto &contour : shape.contours) {
      for (size_t i = 0; i < contour.size(); ++i) {
        const auto a = shifted(contour[i], pose),
                   b = shifted(contour[(i + 1) % contour.size()], pose);
        const auto samples =
            overhang
                ? std::max<int64_t>(1, static_cast<int64_t>(std::ceil(
                                           std::hypot(a.x - b.x, a.y - b.y) /
                                           std::min<int64_t>(20000, overhang))))
                : 1;
        for (int64_t j = 0; j <= samples; ++j) {
          if ((j & 127) == 0)
            clock();
          const pg::Real t = pg::Real(j) / samples;
          pg::Point p{a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t};
          if (!pg::polygon_inside(p, outer)) {
            if (!overhang)
              return false;
            auto distance = std::numeric_limits<pg::Real>::infinity();
            for (size_t e = 0; e < outer.size(); ++e)
              distance = std::min(
                  distance, pg::point_segment(p, outer[e],
                                              outer[(e + 1) % outer.size()]));
            const auto margin =
                std::hypot(a.x - b.x, a.y - b.y) / (2 * samples);
            if (std::sqrt(distance) + margin > overhang)
              return false;
          }
        }
        if (!overhang)
          for (size_t e = 0; e < outer.size(); ++e)
            if (pg::cross(a, b, outer[e]) *
                        pg::cross(a, b, outer[(e + 1) % outer.size()]) <
                    0 &&
                pg::cross(outer[e], outer[(e + 1) % outer.size()], a) *
                        pg::cross(outer[e], outer[(e + 1) % outer.size()], b) <
                    0)
              return false;
        for (const auto &hole : cutouts) {
          if (pg::polygon_inside(a, hole))
            return false;
          for (size_t e = 0; e < hole.size(); ++e)
            if (pg::segment_distance(a, b, hole[e],
                                     hole[(e + 1) % hole.size()]) < 1)
              return false;
        }
      }
      for (const auto &hole : cutouts) {
        std::vector<pg::Point> world;
        for (auto p : contour)
          world.push_back(shifted(p, pose));
        if (pg::polygon_inside(hole.front(), world))
          return false;
      }
    }
    return true;
  }
  // Exclusion metadata parsed once (2026-11-29: the per-call string building and polygon copies of 85 exclusions
  // were 74 % of the placer's time): kind, side, anchor, reason classes and the local outline's box.
  struct ExInfo {
    const ir::Exclusion *ex;
    bool component, escape, lane, cell, both, back;
    int32_t anchor;
    pg::Real x1, y1, x2, y2;
  };
  mutable std::vector<ExInfo> exinfo;
  mutable bool exinfo_ready = false;
  const std::vector<ExInfo> &exclusions_info() const {
    if (!exinfo_ready) {
      for (auto ex : *candidate.db->design->exclusions()) {
        ExInfo e{ex, ex->kind()->str() == "component", false, false, false, false, false, ex->anchor(), 0, 0, 0, 0};
        const std::string reason = ex->reason() ? ex->reason()->str() : std::string();
        e.escape = reason.rfind("escape:", 0) == 0;
        e.lane = reason.rfind("cell: copper lane", 0) == 0;
        e.cell = e.escape || reason.rfind("cell:", 0) == 0;
        const auto side = ex->side()->str();
        e.both = side == "both";
        e.back = side == "B";
        e.x1 = e.y1 = std::numeric_limits<pg::Real>::max();
        e.x2 = e.y2 = std::numeric_limits<pg::Real>::lowest();
        for (auto v : *ex->polygon()->vertices()) {
          e.x1 = std::min(e.x1, pg::Real(v->x())); e.y1 = std::min(e.y1, pg::Real(v->y()));
          e.x2 = std::max(e.x2, pg::Real(v->x())); e.y2 = std::max(e.y2, pg::Real(v->y()));
        }
        exinfo.push_back(e);
      }
      exinfo_ready = true;
    }
    return exinfo;
  }
  // Whether the exclusion's box (moved with its anchor's pose) meets the part's box at `pose`, 3 nm tolerance.
  bool exclusion_box_meets(const ExInfo &e, const pcbdc_pose *anchor, const PlacementShape &shape,
                           const pcbdc_pose &pose) const {
    pg::Real x1 = e.x1, y1 = e.y1, x2 = e.x2, y2 = e.y2;
    if (anchor) {
      pg::Real ax1 = std::numeric_limits<pg::Real>::max(), ay1 = ax1, ax2 = std::numeric_limits<pg::Real>::lowest(), ay2 = ax2;
      for (int k = 0; k < 4; ++k) {
        pg::Point at{k & 1 ? e.x2 : e.x1, k & 2 ? e.y2 : e.y1};
        if (anchor->bottom)
          at.y = -at.y;
        at = pg::rotate(at, anchor->angle_udeg);
        at.x += anchor->x;
        at.y += anchor->y;
        ax1 = std::min(ax1, at.x); ay1 = std::min(ay1, at.y); ax2 = std::max(ax2, at.x); ay2 = std::max(ay2, at.y);
      }
      x1 = ax1; y1 = ay1; x2 = ax2; y2 = ay2;
    }
    const pg::Real m = 3;
    return !(x2 + m < pg::Real(shape.bounds.x1 + pose.x) || x1 - m > pg::Real(shape.bounds.x2 + pose.x) ||
             y2 + m < pg::Real(shape.bounds.y1 + pose.y) || y1 - m > pg::Real(shape.bounds.y2 + pose.y));
  }
  // Triangulations of the exclusion polygons, computed once (2026-11-29: re-triangulating every exclusion on every
  // legality test was most of the placer's time on a board with 85 exclusions, 2.4 M tests per placement).
  mutable std::unordered_map<const ir::Exclusion *, std::vector<std::array<uint32_t, 3>>> exclusion_triangles;
  bool exclusion_overlap(const PlacementShape &shape, const pcbdc_pose &pose,
                         const ir::Exclusion *ex, const pcbdc_pose *anchor) const {
    auto polygon = pg::loop(ex->polygon(), anchor);
    // Bounding boxes first: most exclusions are nowhere near the part.
    pg::Real x1 = std::numeric_limits<pg::Real>::max(), y1 = x1, x2 = std::numeric_limits<pg::Real>::lowest(), y2 = x2;
    for (const auto &q : polygon) {
      x1 = std::min(x1, pg::Real(q.x)); y1 = std::min(y1, pg::Real(q.y));
      x2 = std::max(x2, pg::Real(q.x)); y2 = std::max(y2, pg::Real(q.y));
    }
    const pg::Real m = 3;   // triangle_overlap counts contact within 2 nm: the box test must not be stricter
    if (x2 + m < pg::Real(shape.bounds.x1 + pose.x) || x1 - m > pg::Real(shape.bounds.x2 + pose.x) ||
        y2 + m < pg::Real(shape.bounds.y1 + pose.y) || y1 - m > pg::Real(shape.bounds.y2 + pose.y))
      return false;
    auto cached = exclusion_triangles.find(ex);
    if (cached == exclusion_triangles.end())
      cached = exclusion_triangles.emplace(ex, triangulate(ex->polygon())).first;
    pcbdc_pose origin{};
    for (const auto &t : cached->second) {
      Triangle triangle{polygon[t[0]], polygon[t[1]], polygon[t[2]]};
      for (auto candidate_triangle : shape.triangles)
        if (triangle_overlap(candidate_triangle, pose, triangle, origin))
          return true;
    }
    return false;
  }
  // Two parts joined by a small signal net (at most six pads, not a plane net): one serves pins of the other.
  mutable std::unordered_map<uint64_t, bool> local_partners;
  bool local_partner(uint32_t a, uint32_t b) const {
    const auto key = pair(a, b);
    if (auto it = local_partners.find(key); it != local_partners.end())
      return it->second;
    const auto d = candidate.db->design;
    const auto c = d->components()->Get(a);
    bool found = false;
    for (uint32_t p = c->first_pad(); p < c->first_pad() + c->pad_count() && !found; ++p) {
      const auto net = d->pads()->Get(p)->net();
      if (net < 0 || reference_nets[size_t(net)])
        continue;
      const auto first = candidate.db->net_offsets[uint32_t(net)], end = candidate.db->net_offsets[uint32_t(net) + 1];
      if (end - first > 6)
        continue;
      for (auto j = first; j < end && !found; ++j)
        found = d->pads()->Get(candidate.db->net_pads[j])->component() == b;
    }
    return local_partners[key] = found;
  }
  // The whole (anchored) polygon lies on the board and outside every cutout.
  bool exclusion_on_board(const ir::Exclusion *ex, const pcbdc_pose &pose) const {
    const auto polygon = pg::loop(ex->polygon(), &pose);
    for (size_t k = 0; k < polygon.size(); ++k) {
      const auto a = polygon[k], b = polygon[(k + 1) % polygon.size()];
      if (!pg::polygon_inside(a, outer))
        return false;
      for (size_t j = 0; j < outer.size(); ++j)
        if (pg::segment_distance(a, b, outer[j], outer[(j + 1) % outer.size()]) < 1)
          return false;
      for (const auto &hole : cutouts) {
        if (pg::polygon_inside(a, hole))
          return false;
        for (size_t j = 0; j < hole.size(); ++j)
          if (pg::segment_distance(a, b, hole[j], hole[(j + 1) % hole.size()]) < 1)
            return false;
      }
    }
    for (const auto &hole : cutouts)
      if (!hole.empty() && pg::polygon_inside(hole[0], polygon))
        return false;
    return true;
  }
  // Hard relative placement (option RELATIVE = "A|B|dx_lo|dx_hi|dy_lo|dy_hi;..." in nm, B's origin minus A's):
  // a pose is illegal while the other part of the rule is placed outside the range. A pull in the
  // objective alone does not hold such a rule once both parts are free to move.
  struct RelativeRule { uint32_t a, b; int64_t dx_lo, dx_hi, dy_lo, dy_hi; };
  std::vector<RelativeRule> relative_rules;
  bool relative_parsed = false;
  void parse_relative() {
    relative_parsed = true;
    const char *value = pcbdc::option("RELATIVE");
    if (!value || !*value)
      return;
    const std::string text = value;
    const auto d = candidate.db->design;
    size_t from = 0;
    while (from < text.size()) {
      const auto stop = text.find(';', from);
      const auto item = text.substr(from, stop == std::string::npos ? std::string::npos : stop - from);
      from = stop == std::string::npos ? text.size() : stop + 1;
      std::vector<std::string> field;
      for (size_t a = 0; a <= item.size();) {
        const auto b = item.find('|', a);
        field.push_back(item.substr(a, b == std::string::npos ? std::string::npos : b - a));
        if (b == std::string::npos)
          break;
        a = b + 1;
      }
      if (field.size() != 6)
        continue;
      uint32_t a = UINT32_MAX, b = UINT32_MAX;
      for (uint32_t i = 0; i < d->components()->size(); ++i) {
        if (d->components()->Get(i)->reference()->str() == field[0]) a = i;
        if (d->components()->Get(i)->reference()->str() == field[1]) b = i;
      }
      if (a != UINT32_MAX && b != UINT32_MAX)
        relative_rules.push_back({a, b, std::atoll(field[2].c_str()), std::atoll(field[3].c_str()), std::atoll(field[4].c_str()), std::atoll(field[5].c_str())});
    }
  }
  // Rejected poses per part (relative-rule, board, keep-out and overlap refusals alike), for the placement
  // report's rejected_by_part: which parts the search spent its poses on.
  std::vector<uint64_t> rejected_by;
  // The twelve parts with the most rejected poses, {"REF": count}, most first. It reads the design through the
  // database the engine was given, not through `candidate`: the exported functions move the placed candidate
  // back to the caller before they write the report, so `candidate` may be empty then.
  std::string rejected_by_part_json() const {
    const auto parts = database->design->components();
    std::vector<uint32_t> order;
    for (uint32_t i = 0; i < rejected_by.size() && i < parts->size(); ++i)
      if (rejected_by[i])
        order.push_back(i);
    std::stable_sort(order.begin(), order.end(), [&](uint32_t a, uint32_t b) { return rejected_by[a] > rejected_by[b]; });
    if (order.size() > 12)
      order.resize(12);
    std::string text = "{";
    for (size_t k = 0; k < order.size(); ++k) {
      std::string safe;
      for (char ch : parts->Get(order[k])->reference()->str())
        if (ch != '"' && ch != '\\' && static_cast<unsigned char>(ch) >= 0x20)
          safe += ch;
      text += (k ? ",\"" : "\"") + safe + "\":" + std::to_string(rejected_by[order[k]]);
    }
    return text + "}";
  }
  bool legal(uint32_t index, const pcbdc_pose &pose) {
    const bool ok = legal_pose(index, pose);
    if (!ok && index < rejected_by.size())
      ++rejected_by[index];
    return ok;
  }
  bool legal_pose(uint32_t index, const pcbdc_pose &pose) {
    if (!relative_parsed)
      parse_relative();
    std::optional<Span> stage;
    stage.emplace(lp_s[0], lp_n[0]);
    for (const auto &rule : relative_rules) {
      if (rule.a != index && rule.b != index)
        continue;
      const auto other = rule.a == index ? rule.b : rule.a;
      if (!placed[other])
        continue;
      const auto there = candidate.pose(other);
      const int64_t dx = rule.a == index ? there.x - pose.x : pose.x - there.x, dy = rule.a == index ? there.y - pose.y : pose.y - there.y;
      if (dx < rule.dx_lo || dx > rule.dx_hi || dy < rule.dy_lo || dy > rule.dy_hi)
        return false;
    }
    ++tested;
    if ((tested & 63) == 0)
      clock();
    const auto d = candidate.db->design;
    const auto &shape = variants[index].at(pose.angle_udeg);
    stage.reset(); stage.emplace(lp_s[1], lp_n[1]);
    if (!inside_board(shape, pose, d->components()->Get(index)->overhang_nm()))
      return false;
    if(!hard_halo.empty() && hard_halo[index]>0) {
      const auto gap=pg::square(hard_halo[index]);
      for(const auto &contour:shape.contours)for(size_t k=0;k<contour.size();++k) {
        auto a=shifted(contour[k],pose),b=shifted(contour[(k+1)%contour.size()],pose);
        for(size_t j=0;j<outer.size();++j)
          if(pg::segment_distance(a,b,outer[j],outer[(j+1)%outer.size()])<gap)return false;
        for(const auto &hole:cutouts)for(size_t j=0;j<hole.size();++j)
          if(pg::segment_distance(a,b,hole[j],hole[(j+1)%hole.size()])<gap)return false;
      }
    }
    stage.reset(); stage.emplace(lp_s[2], lp_n[2]);
    for (const auto &info : exclusions_info())
      if (info.component) {
        const auto ex = info.ex;
        const auto anchor = info.anchor;
        // "cell: ..." marks the area of a placement cell (Board.cell): it keeps other parts out, wherever they
        // are placed first, but not the owner's own parts, which are what the area is for.
        // "escape: ..." marks pin escape room (Board.escape_room): a band in front of a pad row. It is closed
        // to every part except those that serve the anchor's pins (its own parts, and parts on a small signal
        // net with it: the protection array at a port, a series resistor), and it must also lie on the board:
        // copper cannot leave a pad row that faces the board edge or a cutout at less than the band's depth.
        // "cell: copper lane ..." is where the cell's own tracks and vias go: only the cell's members (parts with a
        // slot in that owner's cell) may stand there. Admitting every part the owner owns put parts it merely owns
        // (by the default ownership of local nets) on the cell's vias, whose copper was then refused.
        const bool escape_room = info.escape;
        const bool lane = info.lane;
        const bool cell_area = info.cell && !owner_of.empty();
        auto admitted = [&](uint32_t part, uint32_t owner) {
          if (lane)
            return has_slot(owner, part);
          return (cell_area && owner_of[part] == owner) || (escape_room && local_partner(owner, part));
        };
        // Cheapest test first: an exclusion of another part whose box misses this pose cannot refuse it.
        if (anchor != static_cast<int32_t>(index)) {
          if (anchor >= 0 && !placed[static_cast<size_t>(anchor)])
            continue;
          pcbdc_pose ap = anchor < 0 ? pcbdc_pose{} : candidate.pose(static_cast<uint32_t>(anchor));
          if (!exclusion_box_meets(info, anchor < 0 ? nullptr : &ap, shape, pose))
            continue;
        }
        if (anchor >= 0 && admitted(index, uint32_t(anchor)))
          continue;
        if (escape_room && anchor == static_cast<int32_t>(index) && !exclusion_on_board(ex, pose))
          return false;
        if (anchor != static_cast<int32_t>(index) &&
            (info.both || info.back == bool(pose.bottom)) &&
            (anchor < 0 || placed[static_cast<size_t>(anchor)])) {
          pcbdc_pose p = anchor < 0
                          ? pcbdc_pose{}
                          : candidate.pose(static_cast<uint32_t>(anchor));
          if (exclusion_box_meets(info, anchor < 0 ? nullptr : &p, shape, pose) &&
              exclusion_overlap(shape, pose, ex, anchor < 0 ? nullptr : &p))
            return false;
        }
        if (anchor == static_cast<int32_t>(index))
          for (uint32_t j = 0; j < placed.size(); ++j)
            if (placed[j] && j != index && !admitted(j, index) &&
                (info.both || info.back == bool(candidate.pose(j).bottom)) &&
                exclusion_box_meets(info, &pose, current(j), candidate.pose(j)))
              if (exclusion_overlap(current(j), candidate.pose(j), ex, &pose))
                return false;
      }
    stage.reset(); stage.emplace(lp_s[3], lp_n[3]);
    for (uint32_t j = 0; j < placed.size(); ++j)
      if (placed[j] && j != index && pose.bottom == candidate.pose(j).bottom &&
          !overlaps.contains(pair(index, j)))
        if (shapes_overlap(shape, pose, current(j), candidate.pose(j), pair_margin(index, j)))
          return false;
    stage.reset(); stage.emplace(lp_s[4], lp_n[4]);
    const auto rules = d->rules();
    const Bounds body{shape.bounds.x1 + pose.x, shape.bounds.y1 + pose.y,
                      shape.bounds.x2 + pose.x, shape.bounds.y2 + pose.y};
    const auto body_hits = candidate.query(body, UINT32_MAX, hits.data());
    for (size_t h = 0; h < body_hits; ++h) {
      auto raw = d->pads()->Get(hits[h]);
      const auto owner = raw->component();
      if (owner == index || !placed[owner] ||
          overlaps.contains(pair(owner, index)))
        continue;
      auto page = candidate.spatial(owner / page_size);
      const auto &other = page->prepared[hits[h] - page->first_pad];
      if (other.drill_radius > 0 && pth_overlap(shape, pose, other))
        return false;
    }
    for (const auto &local : shape.pads)
      if (local.drill_radius > 0) {
        const auto p = translated(local, pose);
        for (uint32_t j = 0; j < placed.size(); ++j)
          if (placed[j] && j != index && !overlaps.contains(pair(index, j)) &&
              pth_overlap(current(j), candidate.pose(j), p))
            return false;
      }
    stage.reset(); stage.emplace(lp_s[5], lp_n[5]);
    for (const auto &local : shape.pads) {
      const auto p = translated(local, pose);
      if (p.layers) {
        const auto rectangle = pad_rectangle(p);
        const pg::Point center{p.x, p.y};
        if (!pg::polygon_inside(center, outer))
          return false;
        auto edge_clear = [&](const std::vector<pg::Point> &boundary) {
          for (size_t e = 0; e < boundary.size(); ++e)
            if (polygon_pair_distance(
                    rectangle,
                    {boundary[e], boundary[(e + 1) % boundary.size()]}) <
                pg::square(p.corner + rules->edge_nm() + 2))
              return false;
          return true;
        };
        if (!edge_clear(outer))
          return false;
        for (const auto &hole : cutouts)
          if (pg::polygon_inside(center, hole) || !edge_clear(hole))
            return false;
      }
      const auto halo =
          static_cast<int64_t>(std::ceil(std::hypot(p.hx, p.hy) + p.corner)) +
          rules->clearance_nm() + rules->pad_hole_clearance_nm() +
          rules->hole_clearance_nm();
      const Bounds area{static_cast<int64_t>(std::floor(p.x)) - halo,
                        static_cast<int64_t>(std::floor(p.y)) - halo,
                        static_cast<int64_t>(std::ceil(p.x)) + halo,
                        static_cast<int64_t>(std::ceil(p.y)) + halo};
      auto count = candidate.query(area, UINT32_MAX, hits.data());
      auto rectangle = pad_rectangle(p);
      for (size_t h = 0; h < count; ++h) {
        auto raw = d->pads()->Get(hits[h]);
        auto owner = raw->component();
        if (owner == index || !placed[owner])
          continue;
        auto page = candidate.spatial(owner / page_size);
        const auto &other = page->prepared[hits[h] - page->first_pad];
        const auto gap = std::max(
            {rules->clearance_nm(),
             p.net >= 0 ? d->nets()->Get(uint32_t(p.net))->clearance_nm()
                        : int64_t(0),
             other.net >= 0
                 ? d->nets()->Get(uint32_t(other.net))->clearance_nm()
                 : int64_t(0)});
        if ((p.layers & other.layers) && (p.net < 0 || p.net != other.net) &&
            polygon_pair_distance(rectangle, pad_rectangle(other)) <
                pg::square(p.corner + other.corner + gap + 2))
          return false;
        if (p.drill_radius > 0 && other.drill_radius > 0) {
          const auto gap = std::max(rules->hole_clearance_nm(),
                                    rules->pad_hole_clearance_nm());
          const pg::Point pa{p.drill_x, p.drill_y},
              pb{other.drill_x, other.drill_y};
          const auto px = p.drill_hx - p.drill_radius,
                     py = p.drill_hy - p.drill_radius,
                     ox = other.drill_hx - other.drill_radius,
                     oy = other.drill_hy - other.drill_radius;
          const pg::Point pd{p.cs * px + p.sn * py, -p.sn * px + p.cs * py},
              od{other.cs * ox + other.sn * oy, -other.sn * ox + other.cs * oy};
          if (pg::segment_distance(
                  {pa.x - pd.x, pa.y - pd.y}, {pa.x + pd.x, pa.y + pd.y},
                  {pb.x - od.x, pb.y - od.y}, {pb.x + od.x, pb.y + od.y}) <
              pg::square(p.drill_radius + other.drill_radius + gap + 2))
            return false;
        }
      }
    }
    return true;
  }
  bool audit() {
    std::fill(placed.begin(), placed.end(), 1);
    for (uint32_t i = 0; i < placed.size(); ++i)
      if (!legal(i, candidate.pose(i)))
        return false;
    return true;
  }
  // ---- Smooth placement ----
  // optimize_continuous() moves part centres (no rotation, overlaps allowed) by gradient steps
  // on wire length, group cohesion and density; its result is only a target for legalization.
  // target() is where a part wants to be: beside its placed partner pin, else that target.
  pg::Point target(uint32_t index, const Partner **partner = nullptr) const {
    // A placed partner (decoupled device pin, supported device pin) is a
    // more specific goal than the continuous solution or a net centroid.
    if (partner)
      *partner = nullptr;
    if (!partners.empty())
      for (const auto &p : partners[index])
        if (placed[p.other] && p.other != index && !p.pads.empty()) {
          pg::Point sum{};
          for (auto pad : p.pads) {
            auto at = candidate.pad(pad);
            sum.x += at.x;
            sum.y += at.y;
          }
          if (partner)
            *partner = &p;
          return {sum.x / p.pads.size(), sum.y / p.pads.size()};
        }
    if (!continuous.empty())
      return continuous[index];
    const auto d = candidate.db->design;
    auto c = d->components()->Get(index);
    pg::Point sum{};
    long double weight = 0;
    for (uint32_t p = c->first_pad(); p < c->first_pad() + c->pad_count();
         ++p) {
      auto net = d->pads()->Get(p)->net();
      if (net < 0 || reference_nets[static_cast<size_t>(net)])
        continue;
      auto first = candidate.db->net_offsets[static_cast<size_t>(net)],
           end = candidate.db->net_offsets[static_cast<size_t>(net) + 1];
      const auto w = 1.L / std::max<uint32_t>(1, end - first - 1);
      for (auto j = first; j < end; ++j) {
        auto pad = candidate.db->net_pads[j];
        auto owner = d->pads()->Get(pad)->component();
        if (owner == index || !placed[owner])
          continue;
        auto at = candidate.pad(pad);
        sum.x += w * at.x;
        sum.y += w * at.y;
        weight += w;
      }
    }
    if (weight)
      return {sum.x / weight, sum.y / weight};
    if (auto preferred = c->domain()->preferred())
      return {pg::Real(preferred->x()), pg::Real(preferred->y())};
    auto pose = candidate.pose(index);
    return {pg::Real(pose.x), pg::Real(pose.y)};
  }
  // joint: also use the declared placement groups (broad "module" labels weakly) and
  // relationship forces. start > 0 perturbs the starting points of movable parts (seeded).
  void optimize_continuous(bool joint = false, uint64_t start = 0) {
    const auto started = std::chrono::steady_clock::now();
    const auto d = candidate.db->design;
    const size_t count = placed.size();
    require(count <= 4096,
            "Continuous placement pair-density envelope exceeded");
    std::vector<pg::Point> x(count), preference(count), size(count),
        offsets(d->pads()->size());
    std::vector<uint8_t> movable(count);
    std::vector<std::vector<uint32_t>> groups;
    std::vector<pg::Real> group_weight;
    if (joint && d->placement_groups())
      for (auto g : *d->placement_groups()) {
        groups.emplace_back(g->components()->begin(), g->components()->end());
        const auto kind = g->kind()->str();
        group_weight.push_back(kind == "module" ? .1L : kind == "bank" ? 2.L : 1.L);
      }
    else if (auto declared = d->functional_groups())
      for (auto g : *declared)
        groups.emplace_back(g->components()->begin(), g->components()->end());
    else {
      std::unordered_map<std::string, size_t> ids;
      for (uint32_t i = 0; i < count; ++i) {
        auto [at, inserted] = ids.emplace(
            d->components()->Get(i)->module_()->str(), groups.size());
        if (inserted)
          groups.emplace_back();
        groups[at->second].push_back(i);
      }
    }
    functional_groups = groups.size();
    group_weight.resize(groups.size(), 1.L);
    struct Pull {
      std::vector<uint32_t> a, b;
      pg::Real target, weight;
    };
    std::vector<Pull> pulls;
    if (joint && d->relationships())
      for (auto r : *d->relationships())
        if (r->b())
          pulls.push_back({{r->a()->pads()->begin(), r->a()->pads()->end()},
                           {r->b()->pads()->begin(), r->b()->pads()->end()},
                           r->target_nm() < 0 ? 0.L : pg::Real(r->target_nm()) / 1e6L,
                           pg::Real(r->weight())});
    if (joint)
      for (const auto &boost : boosts) {
        bool found = false;
        for (auto &pull : pulls) {
          auto has = [](const std::vector<uint32_t> &v, uint32_t p) {
            return std::find(v.begin(), v.end(), p) != v.end();
          };
          if ((has(pull.a, boost.a) && has(pull.b, boost.b)) ||
              (has(pull.a, boost.b) && has(pull.b, boost.a))) {
            pull.weight *= boost.factor;
            found = true;
          }
        }
        if (!found)
          pulls.push_back({{boost.a}, {boost.b}, 3.L, pg::Real(boost.factor)});
      }
    for (uint32_t i = 0; i < count; ++i) {
      auto c = d->components()->Get(i);
      auto pose = candidate.pose(i);
      x[i] = {pg::Real(pose.x) / 1e6L, pg::Real(pose.y) / 1e6L};
      preference[i] =
          c->domain()->preferred()
              ? pg::Point{pg::Real(c->domain()->preferred()->x()) / 1e6L,
                          pg::Real(c->domain()->preferred()->y()) / 1e6L}
              : x[i];
      movable[i] = !pinned(i);
      const auto &b = current(i).bounds;
      size[i] = {std::max(0.25L, pg::Real(b.x2 - b.x1) / 2e6L),
                 std::max(0.25L, pg::Real(b.y2 - b.y1) / 2e6L)};
      for (uint32_t p = c->first_pad(); p < c->first_pad() + c->pad_count();
           ++p) {
        auto at = candidate.pad(p);
        offsets[p] = {pg::Real(at.x - pose.x) / 1e6L,
                      pg::Real(at.y - pose.y) / 1e6L};
      }
    }
    auto project = [&](pg::Point p, uint32_t i) {
      auto domain = d->components()->Get(i)->domain();
      if (!movable[i])
        return x[i];
      require(
          domain->kind() != ir::DomainKind::Near,
          "Continuous placement Near domains require an anchor transaction");
      auto a = domain->points()->Get(0), b = domain->points()->Get(1);
      const pg::Point lo{pg::Real(a->x()) / 1e6L, pg::Real(a->y()) / 1e6L},
          hi{pg::Real(b->x()) / 1e6L, pg::Real(b->y()) / 1e6L};
      if (domain->kind() == ir::DomainKind::Region)
        return pg::Point{std::clamp(p.x, lo.x, hi.x),
                         std::clamp(p.y, lo.y, hi.y)};
      require(
          domain->kind() == ir::DomainKind::Segment ||
              domain->kind() == ir::DomainKind::Edge,
          "Continuous placement requires explicit domains; Near unsupported");
      auto dx = hi.x - lo.x, dy = hi.y - lo.y, norm = dx * dx + dy * dy;
      auto t = norm ? std::clamp(((p.x - lo.x) * dx + (p.y - lo.y) * dy) / norm,
                                 0.L, 1.L)
                    : 0.L;
      return pg::Point{lo.x + t * dx, lo.y + t * dy};
    };
    auto objective = [&](const std::vector<pg::Point> &at,
                         std::vector<pg::Point> *gradient) {
      if (gradient)
        gradient->assign(count, {});
      pg::Real result = 0;
      for (uint32_t n = 0; n < reference_nets.size(); ++n) {
        if (reference_nets[n])
          continue;
        const auto begin = candidate.db->net_offsets[n],
                   end = candidate.db->net_offsets[n + 1];
        if (end - begin < 2)
          continue;
        for (bool y : {false, true}) {
          pg::Real hi = -1e12L, lo = 1e12L, positive = 0, negative = 0;
          auto value = [&](uint32_t j) {
            auto p = candidate.db->net_pads[j];
            auto owner = d->pads()->Get(p)->component();
            return y ? at[owner].y + offsets[p].y : at[owner].x + offsets[p].x;
          };
          for (auto j = begin; j < end; ++j) {
            auto v = value(j);
            hi = std::max(hi, v);
            lo = std::min(lo, v);
          }
          for (auto j = begin; j < end; ++j) {
            auto v = value(j);
            positive += std::exp(v - hi);
            negative += std::exp(lo - v);
          }
          const auto weight = 1.L / std::sqrt(pg::Real(end - begin - 1));
          result +=
              weight * (hi - lo + std::log(positive) + std::log(negative));
          if (gradient)
            for (auto j = begin; j < end; ++j) {
              auto v = value(j);
              auto owner =
                  d->pads()->Get(candidate.db->net_pads[j])->component();
              auto force = weight * (std::exp(v - hi) / positive -
                                     std::exp(lo - v) / negative);
              if (y)
                (*gradient)[owner].y += force;
              else
                (*gradient)[owner].x += force;
            }
        }
      }
      // Smooth footprint density is an optimization objective only. It is not
      // a routing-feasibility metric or a substitute for exact legalization.
      for (uint32_t i = 0; i < count; ++i)
        for (uint32_t j = 0; j < i; ++j) {
          if (candidate.pose(i).bottom != candidate.pose(j).bottom ||
              overlaps.contains(pair(i, j)) || related(i, j))
            continue;
          auto sx = size[i].x + size[j].x, sy = size[i].y + size[j].y,
               dx = at[i].x - at[j].x, dy = at[i].y - at[j].y;
          auto exponent = (dx * dx / (sx * sx) + dy * dy / (sy * sy)) / 2;
          if (exponent > 18)
            continue;
          auto energy = 2 * std::exp(-exponent);
          result += energy;
          if (gradient) {
            auto fx = -energy * dx / (sx * sx), fy = -energy * dy / (sy * sy);
            (*gradient)[i].x += fx;
            (*gradient)[j].x -= fx;
            (*gradient)[i].y += fy;
            (*gradient)[j].y -= fy;
          }
        }
      for (size_t gi = 0; gi < groups.size(); ++gi) {
        const auto &g = groups[gi];
        const auto gw = group_weight[gi];
        pg::Point center{};
        for (auto i : g) {
          center.x += at[i].x;
          center.y += at[i].y;
        }
        center.x /= g.size();
        center.y /= g.size();
        for (auto i : g) {
          auto dx = at[i].x - center.x, dy = at[i].y - center.y;
          result += .002L * gw * (dx * dx + dy * dy);
          if (gradient) {
            (*gradient)[i].x += .004L * gw * dx;
            (*gradient)[i].y += .004L * gw * dy;
          }
        }
      }
      // Declared relationships: a pull on the nearest pad pair once it is beyond the target distance.
      for (const auto &r : pulls) {
        pg::Real best = 1e30L;
        uint32_t ba = 0, bb = 0;
        for (auto pa : r.a)
          for (auto pb : r.b) {
            const auto oa = d->pads()->Get(pa)->component(), ob = d->pads()->Get(pb)->component();
            const auto dx = at[oa].x + offsets[pa].x - at[ob].x - offsets[pb].x,
                       dy = at[oa].y + offsets[pa].y - at[ob].y - offsets[pb].y;
            const auto v = dx * dx + dy * dy;
            if (v < best)
              best = v, ba = pa, bb = pb;
          }
        const auto oa = d->pads()->Get(ba)->component(), ob = d->pads()->Get(bb)->component();
        if (oa == ob)
          continue;
        const auto dist = std::sqrt(best + 1e-6L), over = dist - r.target;
        if (over <= 0)
          continue;
        result += .1L * r.weight * over * over;
        if (gradient) {
          const auto k = .2L * r.weight * over / dist;
          const auto dx = at[oa].x + offsets[ba].x - at[ob].x - offsets[bb].x,
                     dy = at[oa].y + offsets[ba].y - at[ob].y - offsets[bb].y;
          (*gradient)[oa].x += k * dx;
          (*gradient)[oa].y += k * dy;
          (*gradient)[ob].x -= k * dx;
          (*gradient)[ob].y -= k * dy;
        }
      }
      for (uint32_t i = 0; i < count; ++i) {
        auto dx = at[i].x - preference[i].x, dy = at[i].y - preference[i].y;
        result += .02L * (dx * dx + dy * dy);
        if (gradient) {
          (*gradient)[i].x += .04L * dx;
          (*gradient)[i].y += .04L * dy;
        }
      }
      return result;
    };
    if (start) {
      std::mt19937_64 random(seed * 0x9e3779b97f4a7c15ULL + start);
      std::uniform_real_distribution<double> jitter(-12, 12);
      for (uint32_t i = 0; i < count; ++i)
        if (movable[i] && d->components()->Get(i)->domain()->kind() != ir::DomainKind::Near)
          x[i] = project({x[i].x + jitter(random), x[i].y + jitter(random)}, i);
    }
    smooth_before = double(objective(x, nullptr));
    auto velocity = x;
    for (auto &v : velocity)
      v = {};
    for (uint32_t iteration = 0; iteration < 64; ++iteration) {
      clock();
      std::vector<pg::Point> gradient;
      auto energy = objective(x, &gradient);
      bool accepted = false;
      for (pg::Real step = .4L; step >= .0001L; step /= 2) {
        auto trial = x;
        if (iteration < 16) {
          for (const auto &g : groups) {
            pg::Point delta{};
            bool eligible = true;
            pg::Real lx = -1e12L, ly = lx, hx = 1e12L, hy = hx;
            for (auto i : g) {
              auto dom = d->components()->Get(i)->domain();
              if (dom->kind() != ir::DomainKind::Region) {
                eligible = false;
                break;
              }
              delta.x -= step * gradient[i].x / g.size();
              delta.y -= step * gradient[i].y / g.size();
              auto a = dom->points()->Get(0), b = dom->points()->Get(1);
              lx = std::max(lx, pg::Real(a->x()) / 1e6L - x[i].x);
              hx = std::min(hx, pg::Real(b->x()) / 1e6L - x[i].x);
              ly = std::max(ly, pg::Real(a->y()) / 1e6L - x[i].y);
              hy = std::min(hy, pg::Real(b->y()) / 1e6L - x[i].y);
            }
            if (eligible) {
              delta.x = std::clamp(delta.x, lx, hx);
              delta.y = std::clamp(delta.y, ly, hy);
              for (auto i : g)
                trial[i] = {x[i].x + delta.x, x[i].y + delta.y};
            }
          }
        } else
          for (uint32_t i = 0; i < count; ++i)
            trial[i] =
                project({x[i].x - step * gradient[i].x + .5L * velocity[i].x,
                         x[i].y - step * gradient[i].y + .5L * velocity[i].y},
                        i);
        if (objective(trial, nullptr) <= energy) {
          for (uint32_t i = 0; i < count; ++i)
            velocity[i] = {trial[i].x - x[i].x, trial[i].y - x[i].y};
          x = std::move(trial);
          accepted = true;
          ++smooth_steps;
          if (iteration < 16)
            ++group_steps;
          break;
        }
        for (auto &v : velocity)
          v = {};
      }
      if (!accepted && iteration >= 16)
        break;
    }
    smooth_after = double(objective(x, nullptr));
    continuous = x;
    for (auto &at : continuous) {
      at.x *= 1e6L;
      at.y *= 1e6L;
    }
    smooth_s = std::chrono::duration<double>(std::chrono::steady_clock::now() -
                                             started)
                   .count();
  }
  // ---- Legalization ----
  // Places parts one at a time at exact legal poses, in an order that lets constrained parts
  // choose first: fixed cells, references of relative rules, devices and connectors, cluster
  // members beside their owners, then free passives. Each part tries poses near its target
  // over its allowed rotations. Returns false (with `failure` set) when a part finds no pose.
  bool legalize(bool constrained) {
    Span span{legalize_s, legalize_calls};
    const auto d = candidate.db->design;
    struct RingScope {
      bool &flag;
      ~RingScope() { flag = false; }
    } ring_scope{reserve_rings};
    reserve_rings = clustering && !ring_disabled;
    std::fill(placed.begin(), placed.end(), 0);
    shoves = 0;
    lifts.assign(placed.size(), 0);
    for (auto &cluster : clusters)
      for (auto &member : cluster.members)
        member.attached = member.cell = false;
    // A scoped re-placement (frozen parts) starts from a finished legal placement: its held parts are taken
    // as they stand. Testing them again here would apply the legalizer's own reserves (slot rings, margins
    // of cells not attached yet) to a packed board and refuse parts that have not moved. The audit at
    // the end still checks every part.
    const bool scoped = !frozen.empty();
    for (uint32_t i = 0; i < placed.size(); ++i)
      if (pinned(i)) {
        if (!scoped && !legal(i, candidate.pose(i))) {
          failure = "fixed-anchor-conflict:" +
                    d->components()->Get(i)->reference()->str();
          return false;
        }
        placed[i] = 1;
      }
    if (scoped)
      held_cells();
    // Cells of fixed owners are authored board geometry: on the board before any free part looks for a pose.
    for (auto &cluster : clusters)
      if (placed[cluster.owner] && has_cell(cluster.owner))
        attach_cell(cluster, false);
    std::vector<uint32_t> order;
    for (uint32_t i = 0; i < placed.size(); ++i)
      if (!placed[i])
        order.push_back(i);
    std::stable_sort(order.begin(), order.end(), [&](auto a, auto b) {
      if (constrained) {
        auto slack = [&](uint32_t i) {
          auto c = d->components()->Get(i);
          auto dom = c->domain();
          auto lo = dom->points()->Get(0), hi = dom->points()->Get(1);
          const auto &bounds = current(i).bounds;
          const auto area =
              pg::Real(std::max<int64_t>(1, bounds.x2 - bounds.x1)) *
              std::max<int64_t>(1, bounds.y2 - bounds.y1);
          return (pg::Real(std::abs(hi->x() - lo->x())) + dom->grid_nm()) *
                 (pg::Real(std::abs(hi->y() - lo->y())) + dom->grid_nm()) /
                 area;
        };
        if (slack(a) != slack(b))
          return slack(a) < slack(b);
      }
      return d->components()->Get(a)->pad_count() >
             d->components()->Get(b)->pad_count();
    });
    // Hard relative rules (Board.relative_placement: b sits relative to a): the reference part a is placed
    // before the part that follows it (b), so b's band exists when b looks for a pose. With b first, a
    // free reference (a processor with its memory in a window) had to fit around a part already down.
    if (!relative_parsed)
      parse_relative();
    for (const auto &rule : relative_rules) {
      const auto ia = std::find(order.begin(), order.end(), rule.a), ib = std::find(order.begin(), order.end(), rule.b);
      if (ia != order.end() && ib != order.end() && ib < ia) {
        const auto a = *ia;
        order.erase(ia);
        order.insert(std::find(order.begin(), order.end(), rule.b), a);
      }
    }
    // Owned passives legalize right after their owner, while the space beside
    // its pins is still free, instead of last into whatever remains.
    if (!owner_of.empty()) {
      std::vector<std::vector<uint32_t>> members(placed.size());
      for (auto i : order)
        if (owner_of[i] != UINT32_MAX)
          members[owner_of[i]].push_back(i);
      std::vector<uint8_t> emitted(placed.size());
      std::vector<uint32_t> grouped;
      grouped.reserve(order.size());
      for (auto i : order) {
        if (emitted[i])
          continue;
        emitted[i] = 1;
        grouped.push_back(i);
        for (auto m : members[i])
          if (!emitted[m]) {
            emitted[m] = 1;
            grouped.push_back(m);
          }
      }
      order = std::move(grouped);
    }
    if (!promoted.empty()) {
      std::vector<uint32_t> front;
      for (auto p : promoted)
        if (std::find(order.begin(), order.end(), p) != order.end() && std::find(front.begin(), front.end(), p) == front.end())
          front.push_back(p);
      for (auto i : order)
        if (std::find(front.begin(), front.end(), i) == front.end())
          front.push_back(i);
      order = std::move(front);
    }
    // Cluster members legalize after every primary part (owners, connectors,
    // other devices) so a small owned passive can never block a large part's
    // domain; place_cluster then fits members beside their owners, and members
    // that fit no slot take the ordinary proposal search last.
    // Pass 0: devices, connectors and every segment/edge part. Pass 1: cluster
    // slots, then leftover members. Pass 2: free passives (no owner), so they
    // cannot take the ring around an owner before its own passives arrive.
    std::vector<uint32_t> primary, members, free_passives;
    for (auto i : order) {
      const auto c = d->components()->Get(i);
      if (clustering && cluster_of[i] >= 0 && !cluster_owner(i))
        members.push_back(i);
      else if (clustering && c->pad_count() <= 4 && c->domain()->kind() == ir::DomainKind::Region &&
               !cluster_owner(i))
        free_passives.push_back(i);
      else
        primary.push_back(i);
    }
    for (int pass = 0; pass < 3; ++pass) {
    if (pass == 1) {
      if (!clustering)
        break;
      for (uint32_t i = 0; i < placed.size(); ++i)
        if (placed[i] && cluster_owner(i))
          place_cluster(clusters[size_t(cluster_of[i])]);
    }
    auto work = pass == 0 ? primary : pass == 1 ? members : free_passives;
    for (size_t w = 0; w < work.size(); ++w) {
      const auto i = work[w];
      if (placed[i])
        continue; // attached cluster member already legalized with its owner
      clock();
      const auto component = d->components()->Get(i);
      const auto domain = component->domain();
      const Partner *partner = nullptr;
      const auto goal = target(i, &partner);
      struct Proposal {
        pcbdc_pose pose;
        pg::Real score;
        uint64_t tie;
      };
      std::vector<Proposal> proposals;
      std::unordered_map<int32_t, std::array<pg::Real, 4>> orientation_cost;
      for (auto angle : *domain->rotations_udeg()) {
        auto &coefficient = orientation_cost[angle];
        const auto &shape = variants[i].at(angle);
        for (size_t p = 0; p < shape.pads.size(); ++p) {
          const auto pad_id = component->first_pad() + uint32_t(p);
          const auto at = shape.pads[p];
          if (partner) {
            // Orientation and position follow the partner pins; the pull toward
            // the rest of a rail or plane net is ignored here on purpose.
            if (std::find(partner->own.begin(), partner->own.end(), pad_id) ==
                partner->own.end())
              continue;
            const auto weight = 1.L / partner->pads.size();
            for (auto id : partner->pads) {
              auto q = candidate.pad(id);
              auto dx = at.x - q.x, dy = at.y - q.y;
              coefficient[0] += weight;
              coefficient[1] += 2 * weight * dx;
              coefficient[2] += 2 * weight * dy;
              coefficient[3] += weight * (dx * dx + dy * dy);
            }
            continue;
          }
          const auto net = d->pads()->Get(pad_id)->net();
          if (net < 0 || reference_nets[uint32_t(net)])
            continue;
          auto first = candidate.db->net_offsets[uint32_t(net)],
               end = candidate.db->net_offsets[uint32_t(net) + 1];
          const auto weight = .02L / std::max<uint32_t>(1, end - first - 1);
          for (auto j = first; j < end; ++j) {
            auto id = candidate.db->net_pads[j];
            if (d->pads()->Get(id)->component() == i)
              continue;
            auto q = candidate.pad(id);
            auto dx = at.x - q.x, dy = at.y - q.y;
            coefficient[0] += weight;
            coefficient[1] += 2 * weight * dx;
            coefficient[2] += 2 * weight * dy;
            coefficient[3] += weight * (dx * dx + dy * dy);
          }
        }
      }
      std::mt19937_64 random(seed ^ uint64_t(i) * 0x9e3779b97f4a7c15ULL);
      auto offer = [&](int64_t x, int64_t y) {
        for (auto a : *domain->rotations_udeg()) {
          ++orientation_proposals;
          if ((orientation_proposals & 511) == 0)
            clock();
          pcbdc_pose pose{x,
                       y,
                       a,
                       static_cast<uint8_t>(component->pose()->bottom()),
                       {0, 0, 0}};
          auto score = pg::square(pg::Real(x) - goal.x) +
                       pg::square(pg::Real(y) - goal.y);
          // Discrete orientation uses exact transformed pad locations. Smooth
          // placement holds orientation fixed and makes no orientation claim.
          const auto &coefficient = orientation_cost.at(a);
          score += coefficient[0] *
                       (pg::square(pg::Real(x)) + pg::square(pg::Real(y))) +
                   coefficient[1] * x + coefficient[2] * y + coefficient[3];
          proposals.push_back(
              {pose, score, seed ? random() : proposals.size()});
          require(proposals.size() <= 200000,
                  "Placement proposal memory budget exceeded");
        }
      };
      if (domain->kind() == ir::DomainKind::Region) {
        auto lo = domain->points()->Get(0), hi = domain->points()->Get(1);
        const auto grid = std::max<int64_t>(1, domain->grid_nm());
        for (auto y = lo->y(); y <= hi->y(); y += grid)
          for (auto x = lo->x(); x <= hi->x(); x += grid)
            offer(x, y);
      } else if (domain->kind() == ir::DomainKind::Segment ||
                 domain->kind() == ir::DomainKind::Edge) {
        auto a = domain->points()->Get(0), b = domain->points()->Get(1);
        const auto dx = b->x() - a->x(), dy = b->y() - a->y();
        const auto units = std::gcd(std::abs(dx), std::abs(dy));
        if (!units)
          offer(a->x(), a->y());
        else {
          const auto ux = dx / units, uy = dy / units;
          const auto stride = std::max<int64_t>(
              1, int64_t(std::ceil(pg::Real(domain->grid_nm()) /
                                   std::hypot(pg::Real(ux), pg::Real(uy)))));
          require(units / stride <= 50000,
                  "Placement segment sampling budget exceeded");
          for (int64_t j = 0; j < units; j += stride)
            offer(a->x() + j * ux, a->y() + j * uy);
          offer(b->x(), b->y());
        }
      } else
        throw std::runtime_error("Native placement for Near domains requires "
                                 "an explicit anchor transaction");
      std::stable_sort(proposals.begin(), proposals.end(),
                       [&](const Proposal &a, const Proposal &b) {
                         if (a.score != b.score)
                           return a.score < b.score;
                         return a.tie < b.tie;
                       });
      bool accepted = false;
      // A cell owner takes the best pose where its whole cell is legal, and the cell with it. Without
      // such a pose it is placed alone (second round) and the slots that fit there are attached.
      const bool with_cell = cluster_owner(i) && has_cell(i);
      for (int round = with_cell ? 0 : 1; round < 2 && !accepted; ++round) {
        for (const auto &proposal : proposals) {
          if (!legal(i, proposal.pose)) {
            rejected_geometry += round == (with_cell ? 0 : 1);
            continue;
          }
          candidate.set(i, proposal.pose);
          placed[i] = 1;
          bool refused = false;
          if (round == 0) {
            Span cell_span{owner_cell_s, owner_cell_calls};
            refused = attach_cell(clusters[size_t(cluster_of[i])], true);
          }
          if (refused) {
            placed[i] = 0;
            ++cell_owner_poses_rejected;
            if ((cell_owner_poses_rejected & 63) == 0)
              clock();
            continue;
          }
          accepted = true;
          break;
        }
        if (accepted && with_cell && round == 1) {
          ++cell_owners_split;
          attach_cell(clusters[size_t(cluster_of[i])], false);
        }
      }
      if (!accepted && shoves < max_shoves) {
        Span shove_span{shove_s, shove_calls};
        // Shove: the best poses where only a few liftable parts stand in the way (bounding boxes with a 0.5 mm
        // margin); lift them, test, and keep the pose if it is now legal.
        const int64_t margin = 500000;
        size_t looked = 0;
        for (const auto &proposal : proposals) {
          if (++looked > shove_poses)
            break;
          const auto &own = variants[i].at(proposal.pose.angle_udeg).bounds;
          const Bounds body{own.x1 + proposal.pose.x - margin, own.y1 + proposal.pose.y - margin,
                            own.x2 + proposal.pose.x + margin, own.y2 + proposal.pose.y + margin};
          std::vector<uint32_t> blockers;
          for (uint32_t j = 0; j < placed.size() && blockers.size() <= max_lift; ++j) {
            if (!placed[j] || j == i || pinned(j) || lifts[j] >= max_lifted)
              continue;
            if (clustering && cluster_of[j] >= 0 && (!cluster_owner(j) || has_cell(j)))
              continue; // cell owners and cluster members move with their cluster, not alone
            const auto pj = candidate.pose(j);
            if (pj.bottom != proposal.pose.bottom)
              continue;
            const auto &bj = current(j).bounds;
            if (bj.x2 + pj.x < body.x1 || bj.x1 + pj.x > body.x2 || bj.y2 + pj.y < body.y1 || bj.y1 + pj.y > body.y2)
              continue;
            blockers.push_back(j);
          }
          if (blockers.empty() || blockers.size() > max_lift)
            continue;
          for (auto j : blockers)
            placed[j] = 0;
          if (legal(i, proposal.pose)) {
            candidate.set(i, proposal.pose);
            placed[i] = 1;
            accepted = true;
            ++shoves;
            ++shoves_total;
            for (auto j : blockers) {
              ++lifts[j];
              work.push_back(j);
            }
            if (with_cell)
              attach_cell(clusters[size_t(cluster_of[i])], false);
            break;
          }
          for (auto j : blockers)
            placed[j] = 1;
        }
      }
      if (!accepted) {
        failure = "no-legal-pose-found-in-sampled-domain:" +
                  component->reference()->str();
        failed_part = i;
        return false;
      }
    }
    }
    return audit();
  }
  // Basic entry point (pcbdc_place): smooth placement, then up to four legalization attempts
  // (with and without the smooth targets; `constrained` puts the parts with the least freedom
  // in their domain first).
  // Promote the part that failed the last legalization; false when there is nothing new to try.
  bool promote() {
    if (failed_part == UINT32_MAX || promotion_rounds >= max_promotions ||
        std::find(promoted.begin(), promoted.end(), failed_part) != promoted.end())
      return false;
    if (!relative_parsed)
      parse_relative();
    for (const auto &rule : relative_rules)
      if (rule.b == failed_part && !pinned(rule.a) &&
          std::find(promoted.begin(), promoted.end(), rule.a) == promoted.end())
        promoted.push_back(rule.a);
    promoted.push_back(failed_part);
    failed_part = UINT32_MAX;
    ++promotion_rounds;
    ++promotions_total;
    return true;
  }
  bool run() {
    promoted.clear();
    failed_part = UINT32_MAX;
    promotion_rounds = 0;
    const Candidate initial = candidate;
    optimize_continuous();
    const auto optimized = continuous;
    for (unsigned attempt = 0; attempt < 4; ++attempt) {
      ++legalizer_attempts;
      if (attempt)
        candidate = initial;
      continuous = attempt < 2 ? optimized : std::vector<pg::Point>{};
      if (legalize(attempt % 2)) {
        used_continuous_targets = attempt < 2;
        failure.clear();
        return true;
      }
    }
    while (promote()) {
      candidate = initial;
      continuous = optimized;
      if (legalize(false)) {
        used_continuous_targets = true;
        failure.clear();
        return true;
      }
    }
    return false;
  }
  // ---- Joint placement ----
  // run_joint (pcbdc_place_joint): several seeded starts, each a smooth placement and a
  // legalization; the best start is refined by anneal(), which proposes legal moves
  // (in_domain_move, cluster_move) and accepts them by the change in the joint objective.
  // snap_to_grid() is the optional last pass that aligns free parts to the profile grid.
  std::ostringstream joint_log;
  bool in_domain_move(uint32_t i, pcbdc_pose &pose, std::mt19937_64 &random, double scale) {
    auto domain = candidate.db->design->components()->Get(i)->domain();
    std::normal_distribution<double> step(0, scale * 1e6);
    if (domain->kind() == ir::DomainKind::Region) {
      auto lo = domain->points()->Get(0), hi = domain->points()->Get(1);
      pose.x = std::clamp<int64_t>(pose.x + int64_t(step(random)), lo->x(), hi->x());
      pose.y = std::clamp<int64_t>(pose.y + int64_t(step(random)), lo->y(), hi->y());
    } else if (domain->kind() == ir::DomainKind::Segment ||
               domain->kind() == ir::DomainKind::Edge) {
      auto a = domain->points()->Get(0), b = domain->points()->Get(1);
      const double dx = double(b->x() - a->x()), dy = double(b->y() - a->y()),
                   length = std::hypot(dx, dy);
      if (length < 1)
        return false;
      double t = ((pose.x - a->x()) * dx + (pose.y - a->y()) * dy) / (length * length);
      t = std::clamp(t + step(random) / length, 0.0, 1.0);
      pose.x = a->x() + int64_t(std::llround(t * dx));
      pose.y = a->y() + int64_t(std::llround(t * dy));
    } else
      return false;
    // Grid snapping applies to free (Region) parts only: a segment or edge
    // part must stay on its declared line.
    const bool region = domain->kind() == ir::DomainKind::Region && !layout_profile().grid_final_pass;
    pose.x = snap_nm(pose.x, region ? snap_grid_nm : 0);
    pose.y = snap_nm(pose.y, region ? snap_grid_nm : 0);
    if (region && snap_grid_nm > 1000) {
      auto lo = domain->points()->Get(0), hi = domain->points()->Get(1);
      pose.x = std::clamp<int64_t>(pose.x, lo->x(), hi->x());
      pose.y = std::clamp<int64_t>(pose.y, lo->y(), hi->y());
    }
    return true;
  }
  const int64_t snap_grid_nm = layout_profile().grid_nm;
  // Final pass when the layout profile sets pretty > 0: move each free part to the nearest grid pose when
  // that is legal and costs at most pretty x w_grid x (average cost per part).
  // Annealing keeps its full resolution; the grid is applied where it is free.
  std::string snap_to_grid(JointEvaluator &ev) {
    const auto &prof = layout_profile();
    uint32_t tried = 0, snapped = 0, illegal = 0, costly = 0;
    const int64_t g = prof.grid_nm;
    if (g > 1000 && prof.grid_final_pass) {
      const double budget = prof.factor(prof.w_grid) * std::abs(ev.total()) / double(std::max<size_t>(1, variants.size()));
      for (uint32_t i = 0; i < variants.size(); ++i) {
        auto domain = candidate.db->design->components()->Get(i)->domain();
        if (domain->kind() != ir::DomainKind::Region || pinned(i))
          continue;
        const auto pose = candidate.pose(i);
        pcbdc_pose target = pose;
        auto lo = domain->points()->Get(0), hi = domain->points()->Get(1);
        target.x = std::clamp<int64_t>(snap_nm(pose.x, g), lo->x(), hi->x());
        target.y = std::clamp<int64_t>(snap_nm(pose.y, g), lo->y(), hi->y());
        if (target.x == pose.x && target.y == pose.y)
          continue;
        ++tried;
        if (!legal(i, target)) {
          ++illegal;
          continue;
        }
        const double change = ev.delta(i, target);
        if (change > budget) {
          ++costly;
          continue;
        }
        candidate.set(i, target);
        ev.commit(i, target);
        ++snapped;
      }
    }
    std::ostringstream out;
    out << "{\"grid_nm\":" << g << ",\"final_pass\":" << (prof.grid_final_pass ? "true" : "false")
        << ",\"tried\":" << tried << ",\"snapped\":" << snapped << ",\"illegal\":" << illegal
        << ",\"costly\":" << costly << "}";
    return out.str();
  }
  // Bounded by max_moves when given (independent of machine load); seconds is then a safety limit.
  std::string anneal(double seconds, JointEvaluator &ev, uint64_t max_moves = 0) {
    Span span{anneal_s, anneal_calls};
    const auto d = candidate.db->design;
    std::fill(placed.begin(), placed.end(), 1);
    std::vector<uint32_t> free;
    for (uint32_t i = 0; i < placed.size(); ++i) {
      auto kind = d->components()->Get(i)->domain()->kind();
      if ((kind == ir::DomainKind::Region || kind == ir::DomainKind::Segment ||
           kind == ir::DomainKind::Edge) && !cluster_attached(i) && !pinned(i))
        free.push_back(i);
    }
    std::mt19937_64 random(seed ^ 0x5bd1e995ULL);
    std::uniform_real_distribution<double> unit(0, 1);
    const double initial = ev.total();
    if (free.empty())
      return "{\"moves\":0}";
    std::uniform_int_distribution<size_t> pick(0, free.size() - 1);
    auto propose = [&](uint32_t i, double scale, pcbdc_pose &pose) {
      pose = candidate.pose(i);
      auto rotations = d->components()->Get(i)->domain()->rotations_udeg();
      if (rotations->size() > 1 && unit(random) < .15) {
        pose.angle_udeg = rotations->Get(uint32_t(random() % rotations->size()));
        return pose.angle_udeg != candidate.pose(i).angle_udeg;
      }
      return in_domain_move(i, pose, random, scale);
    };
    // Temperature from the typical uphill change of a 2 mm move.
    double sample = 0;
    uint32_t sampled = 0;
    for (uint32_t k = 0; k < 400; ++k) {
      const auto i = free[pick(random)];
      pcbdc_pose pose;
      if (!propose(i, 2, pose))
        continue;
      const double change = ev.delta(i, pose);
      if (change > 0)
        sample += change, ++sampled;
    }
    const double t0 = sampled ? sample / sampled : 1, t1 = t0 * 1e-3;
    const auto begin = std::chrono::steady_clock::now();
    const auto until = begin + std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                                   std::chrono::duration<double>(seconds));
    uint64_t moves = 0, accepted = 0, illegal = 0;
    double elapsed = 0, temperature = t0;
    // Early stop: no 0.1% objective improvement for 20% of the move budget
    // (or, without one, max(1 s, 20% of the time budget)).
    double mark = ev.total();
    auto improved_at = begin;
    uint64_t improved_move = 0;
    const uint64_t patience_moves = max_moves / 5;
    const auto patience = std::chrono::duration_cast<std::chrono::steady_clock::duration>(
        std::chrono::duration<double>(std::max(1.0, .2 * seconds)));
    bool stalled = false, deadline_hit = false;
    deadline = until + std::chrono::seconds(5);
    if (bin_density > 0) {
      ev.init_bins(bin_density, bin_target);
      bin_cost_initial = ev.bin_cost;
      mark = ev.total();
    }
    courtyard_margin_nm = 20000;
    escape_halo_nm = 400000;
    prepare_escape_halos();
    while (true) {
      if ((moves & 255) == 0) {
        const auto now = std::chrono::steady_clock::now();
        if (now >= until) {
          deadline_hit = true;
          break;
        }
        if (max_moves && moves >= max_moves)
          break;
        // With a move budget the temperature follows the move count, not the clock.
        elapsed = max_moves ? double(moves) / double(max_moves)
                            : std::chrono::duration<double>(now - begin).count() / seconds;
        if ((moves & 16383) == 0) {
          const double value = ev.total();
          if (value < mark * (1 - 1e-3))
            mark = value, improved_at = now, improved_move = moves;
          else if (max_moves ? moves - improved_move > patience_moves
                             : now - improved_at > patience) {
            stalled = true;
            break;
          }
        }
        temperature = t0 * std::pow(t1 / t0, elapsed);
        if (inflation_pct && max_moves && inflation_updates < 3 &&
            moves >= (inflation_updates + 1) * max_moves / 5)
          inflate(ev);
        if (route_demand > 0 && max_moves && demand_updates < 4 &&
            moves >= (demand_updates + 1) * max_moves * 3 / 20) {
          // Refresh the demand snapshot at 15/30/45/60% of the budget; the
          // objective changes, so the stall detector restarts from here.
          ev.demand_weight = route_demand;
          const auto router = ev.coarse();
          if (demand_updates == 0)
            demand_first_overflow = router.overflow;
          ev.set_demand(router);
          ++demand_updates;
          mark = ev.total(), improved_at = now, improved_move = moves;
        }
      }
      ++moves;
      const auto i = free[pick(random)];
      pcbdc_pose pose;
      if (!propose(i, std::max(.2, 8 * (1 - elapsed)), pose))
        continue;
      if (cluster_owner(i)) {
        // An owner and its attached passives move as one rigid body.
        if (cluster_move(i, pose, temperature, ev, random, unit, illegal) == 1)
          ++accepted;
        continue;
      }
      const double change = ev.delta(i, pose);
      if (change > 0 && unit(random) >= std::exp(-change / temperature))
        continue;
      if (!legal(i, pose)) {
        ++illegal;
        continue;
      }
      candidate.set(i, pose);
      ev.commit(i, pose);
      ++accepted;
    }
    courtyard_margin_nm = 0;
    escape_halo_nm = 0;
    const double used = std::chrono::duration<double>(std::chrono::steady_clock::now() - begin).count();
    ev.full();
    std::ostringstream out;
    out.precision(9);
    out << "{\"moves\":" << moves << ",\"accepted\":" << accepted
        << ",\"illegal_after_acceptance\":" << illegal << ",\"t0\":" << t0
        << ",\"initial_total\":" << initial << ",\"final_total\":" << ev.total()
        << ",\"budget_s\":" << seconds << ",\"seconds\":" << used
        << ",\"stalled_early_stop\":" << (stalled ? "true" : "false")
        << ",\"move_budget\":" << max_moves
        << ",\"time_fallback_hit\":" << (deadline_hit ? "true" : "false")
        << ",\"moves_per_s\":" << moves / std::max(1e-9, used);
    if (bin_density > 0)
      out << ",\"bin_density\":{\"weight\":" << bin_density << ",\"target\":" << bin_target
          << ",\"bin_mm\":" << ev.bin_size << ",\"cost_initial\":" << bin_cost_initial
          << ",\"cost_final\":" << ev.bin_cost << '}';
    if (route_demand > 0)
      out << ",\"route_demand\":{\"weight\":" << route_demand
          << ",\"updates\":" << demand_updates
          << ",\"coarse_overflow_first\":" << demand_first_overflow
          << ",\"coarse_overflow_final\":" << ev.coarse().overflow
          << ",\"demand_cost_final\":" << ev.demand_cost << '}';
    if (inflation_pct)
      out << ",\"inflation\":{\"pct\":" << inflation_pct
          << ",\"updates\":" << inflation_updates
          << ",\"inflated_parts\":" << inflated_parts
          << ",\"max_tile_ratio\":" << inflation_max_ratio
          << ",\"coarse_overflow_first\":" << inflation_first_overflow
          << ",\"coarse_overflow_last\":" << inflation_last_overflow
          << ",\"coarse_overflow_final\":" << ev.coarse().overflow << '}';
    out << '}';
    return out.str();
  }
  bool run_joint(uint32_t starts, double seconds, uint64_t max_moves = 0) {
    const Candidate initial = candidate;
    std::optional<Candidate> best;
    double best_total = 0;
    auto best_clusters = clusters;
    const double share = seconds * .5 / starts;
    joint_log << "{\"starts\":[";
    for (uint32_t s = 0; s < starts; ++s) {
      promoted.clear();
      failed_part = UINT32_MAX;
      promotion_rounds = 0;
      candidate = initial;
      deadline = std::chrono::steady_clock::now() +
                 std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                     std::chrono::duration<double>(share));
      bool ok = false;
      std::string why;
      try {
        optimize_continuous(true, s);
        const auto optimized = continuous;
        for (unsigned attempt = 0; attempt < 2 && !ok; ++attempt) {
          if (attempt)
            candidate = initial;
          continuous = optimized;
          ok = legalize(attempt % 2);
        }
        if (!ok && clustering) {
          // Reserved slot rings can exhaust a dense board; retry without them
          // rather than fail the start (members then fall back individually).
          candidate = initial;
          continuous = optimized;
          ring_disabled = true;
          ok = legalize(false);
          ring_disabled = false;
          if (ok)
            why = "legalized-without-cluster-rings";
        }
        while (!ok && promote()) {
          candidate = initial;
          continuous = optimized;
          ok = legalize(false);
          if (ok)
            why = "legalized-after-promoting-" + std::to_string(promoted.size());
        }
      } catch (const std::runtime_error &error) {
        why = error.what();
      }
      if (ok && shoves)
        why += std::string(why.empty() ? "" : "; ") + "shoved-" + std::to_string(shoves);
      double total = 0;
      if (ok) {
        JointEvaluator ev(candidate, {}, boosts);
        total = ev.total();
        // A start that left a passive with a declared pin distance unattached (its IC landed against
        // a region edge) pays for it: annealing alone rarely brings a large part back from far away.
        if (clustering)
          for (const auto &cluster : clusters)
            for (const auto &member : cluster.members)
              if (!member.attached && member.part < authored_partner.size() && authored_partner[member.part])
                total += 20'000;
        // Attachments belong to the start they were made in: keep them with its poses, so the
        // anneal never combines one start's offsets with another start's poses.
        if (!best || total < best_total)
          best = candidate, best_total = total, best_clusters = clusters;
      }
      joint_log << (s ? "," : "") << "{\"start\":" << s << ",\"legal\":" << (ok ? "true" : "false")
                << ",\"total\":" << total << ",\"failure\":\"" << (ok ? "" : why.empty() ? failure : why) << "\"}";
    }
    joint_log << "]";
    if (!best) {
      candidate = initial;
      joint_log << "}";
      return false;
    }
    candidate = *best;
    clusters = best_clusters;
    JointEvaluator ev(candidate, {}, boosts);
    joint_log << ",\"selected_total\":" << best_total << ",\"anneal\":" << anneal(seconds * .5, ev, max_moves);
    joint_log << ",\"snap\":" << snap_to_grid(ev);
    joint_log << ",\"cells\":" << cells_json();
    ev.full();
    joint_log << ",\"objective\":" << ev.report(0, seed) << "}";
    failure.clear();
    return audit();
  }
  // ---- Clusters and cells ----
  // Member functions and fields from clusters.hpp, included here inside the class body.
#include "clusters.hpp"
  // ---- Report ----
  // JSON of the run: status, counts, timings, the halos and cluster statistics that applied.
  std::string report(bool success) const {
    std::ostringstream out;
    out << "{\"hard_clearances\":[";
    bool comma=false;
    for(uint32_t i=0;i<hard_halo.size();++i)if(hard_halo[i]>0) {
      out<<(comma?",":"")<<"{\"component\":"<<i<<",\"minimum_nm\":"<<double(hard_halo[i])<<",\"verified\":"<<(success?"true":"false")<<"}";comma=true;
    }
    out << "],\"status\":\""
        << (success ? "native-legalized" : "placement-incomplete")
        << "\",\"placed_components\":"
        << std::count(placed.begin(), placed.end(), uint8_t(1))
        << ",\"components\":" << placed.size() << ",\"poses_tested\":" << tested
        << ",\"geometry_rejections\":" << rejected_geometry
        << ",\"rejected_by_part\":" << rejected_by_part_json()
        << ",\"declared_overlap_exceptions\":" << overlaps.size()
        << ",\"elapsed_s\":"
        << std::chrono::duration<double>(std::chrono::steady_clock::now() -
                                         start)
               .count()
        << ",\"seed\":" << seed
        << ",\"continuous\":{\"functional_groups\":" << functional_groups
        << ",\"group_steps\":" << group_steps
        << ",\"accepted_steps\":" << smooth_steps
        << ",\"objective_before\":" << smooth_before
        << ",\"objective_after\":" << smooth_after
        << ",\"seconds\":" << smooth_s
        << ",\"orientation_proposals\":" << orientation_proposals
        << ",\"legalizer_attempts\":" << legalizer_attempts
        << ",\"profile\":{\"legalize_s\":" << legalize_s << ",\"legalize_calls\":" << legalize_calls
        << ",\"owner_cell_s\":" << owner_cell_s << ",\"owner_cell_calls\":" << owner_cell_calls
        << ",\"shove_s\":" << shove_s << ",\"shove_calls\":" << shove_calls << ",\"shoves\":" << shoves_total
        << ",\"promotions\":" << promotions_total << ",\"anneal_s\":" << anneal_s << ",\"anneal_calls\":" << anneal_calls
        << ",\"poses_tested\":" << tested << ",\"legal_stages_s\":[" << lp_s[0] << "," << lp_s[1] << "," << lp_s[2] << ","
        << lp_s[3] << "," << lp_s[4] << "," << lp_s[5] << "],\"legal_stages_n\":[" << lp_n[0] << "," << lp_n[1] << ","
        << lp_n[2] << "," << lp_n[3] << "," << lp_n[4] << "," << lp_n[5] << "]}"
        << ",\"clusters\":{\"enabled\":" << (clustering ? "true" : "false")
        << ",\"built\":" << clusters_built << ",\"members\":" << cluster_members_total
        << ",\"attached\":" << cluster_members_placed << ",\"fallback\":" << cluster_members_fallback
        << ",\"fallback_no_slot\":" << cluster_fallback_no_slot << ",\"fallback_illegal\":" << cluster_fallback_illegal
        << ",\"fallback_why\":{\"board\":" << fb_board << ",\"owner\":" << fb_owner << ",\"sibling\":" << fb_sibling
        << ",\"other_member\":" << fb_other_member << ",\"other_part\":" << fb_other_part << ",\"pads\":" << fb_pads << "}"
        << ",\"fallback_examples\":[" << [&] { std::string s; for (size_t k = 0; k < fallback_examples.size(); ++k) s += (k ? "," : "") + fallback_examples[k]; return s; }() << "]"
        << ",\"cells\":" << cells_json()
        << ",\"moves\":" << cluster_moves << ",\"moves_accepted\":" << cluster_moves_accepted
        << ",\"gap_nm\":" << cluster_gap_nm << "}"
        << ",\"continuous_targets_retained\":"
        << (used_continuous_targets ? "true" : "false")
        << ",\"features\":\"authored groups/modules; smoothed signal "
           "wirelength, Gaussian footprint density, group cohesion and "
           "declared preference; uncalibrated for routability\"}"
        << ",\"proposal_objective\":\"declared domains and neighbor proximity; "
           "not a routability score\",\"failure\":\""
        << failure << "\"" << (joint_log.str().empty() ? "" : ",\"joint\":" + joint_log.str()) << "}";
    return out.str();
  }
};
// ---- Part 3: placement_valid ----
// True when every part of the candidate passes legal() at its current pose. Works on a copy.
bool placement_valid(const Candidate &c) {
  Candidate copy = c;
  PlacementEngine engine(copy, 30, 0);
  return engine.audit();
}
} // namespace pcbdc::native
// ---- Part 4: exported functions ----
// place_joint_impl carries every argument; the three exported pcbdc_place_joint variants pass it
// fewer or more of them.
extern "C" {
const char *pcbdc_place(pcbdc_candidate *c, double seconds, uint64_t seed) {
  return guard(
      [&] {
        require(c, "Null candidate");
        Candidate trial = c->value;
        PlacementEngine engine(trial, seconds, seed);
        bool success = engine.run();
        c->value = std::move(trial);
        response = engine.report(success);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
static const char *place_joint_impl(pcbdc_candidate *c, double seconds, uint64_t seed,
                           uint32_t starts, uint64_t moves,
                           const uint32_t *boost_pads, const double *boost_factors,
                           size_t boosts, uint32_t escape_scale_pct,
                           const uint32_t *halo_components,
                           const int64_t *halo_nm, size_t halo_count,
                           uint32_t inflation_pct, double route_demand,
                           double bin_density, double bin_target,
                           const uint32_t *hard_components,const int64_t *hard_nm,size_t hard_count,
    const uint32_t *frozen_components=nullptr,size_t frozen_count=0) {
  return guard(
      [&] {
        require(c, "Null candidate");
        require(boosts <= 100'000 && (!boosts || (boost_pads && boost_factors)),
                "Invalid joint placement boosts");
        require(starts >= 1 && starts <= 64, "Invalid joint placement starts");
        require(escape_scale_pct <= 400, "Invalid escape halo scale");
        Candidate trial = c->value;
        PlacementEngine engine(trial, seconds + 10, seed);
        engine.escape_scale_pct = escape_scale_pct;
        require(inflation_pct <= 400, "Invalid inflation scale");
        engine.inflation_pct = inflation_pct;
        require(std::isfinite(route_demand) && route_demand >= 0 && route_demand <= 10'000,
                "Invalid route-demand weight");
        engine.route_demand = route_demand;
        require(std::isfinite(bin_density) && bin_density >= 0 && bin_density <= 1e6 &&
                    std::isfinite(bin_target) && bin_target > 0 && bin_target <= 1,
                "Invalid bin density settings");
        engine.bin_density = bin_density;
        engine.bin_target = bin_target;
        const auto parts = c->value.db->design->components()->size();
        require(hard_count<=parts && (!hard_count || (hard_components&&hard_nm)),"Invalid hard placement clearance");
        if(hard_count)engine.hard_halo.assign(parts,0);
        for(size_t k=0;k<hard_count;++k) {
          require(hard_components[k]<parts && hard_nm[k]>=0 && hard_nm[k]<=10'000'000,"Invalid hard placement clearance");
          engine.hard_halo[hard_components[k]]=pg::Real(hard_nm[k]);
        }
        require(frozen_count<=parts && (!frozen_count || frozen_components),"Invalid frozen placement parts");
        if(frozen_count)engine.frozen.assign(parts,0);
        for(size_t k=0;k<frozen_count;++k) {
          require(frozen_components[k]<parts,"Invalid frozen placement parts");
          engine.frozen[frozen_components[k]]=1;
        }
        require(halo_count <= parts && (!halo_count || (halo_components && halo_nm)),
                "Invalid placement halo feedback");
        if (halo_count)
          engine.extra_halo.assign(parts, 0);
        for (size_t k = 0; k < halo_count; ++k) {
          require(halo_components[k] < parts && halo_nm[k] >= 0 &&
                      halo_nm[k] <= 3'000'000,
                  "Invalid placement halo feedback");
          engine.extra_halo[halo_components[k]] = pg::Real(halo_nm[k]);
        }
        require(moves <= 1'000'000'000, "Joint placement move budget exceeded");
        const auto pads = c->value.db->design->pads()->size();
        for (size_t k = 0; k < boosts; ++k) {
          require(boost_pads[2 * k] < pads && boost_pads[2 * k + 1] < pads &&
                      std::isfinite(boost_factors[k]) && boost_factors[k] > 0 &&
                      boost_factors[k] <= 1000,
                  "Invalid joint placement boost");
          engine.boosts.push_back({boost_pads[2 * k], boost_pads[2 * k + 1], boost_factors[k]});
        }
        bool success = engine.run_joint(starts, seconds, moves);
        if (success)
          c->value = std::move(trial);
        response = engine.report(success);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_place_joint(pcbdc_candidate *c,double seconds,uint64_t seed,
    uint32_t starts,uint64_t moves,const uint32_t *pads,const double *factors,
    size_t boosts,uint32_t escape,const uint32_t *components,const int64_t *halos,
    size_t count,uint32_t inflation,double demand,double density,double target) {
  return place_joint_impl(c,seconds,seed,starts,moves,pads,factors,boosts,escape,
      components,halos,count,inflation,demand,density,target,nullptr,nullptr,0);
}
const char *pcbdc_place_joint_clearance(pcbdc_candidate *c,double seconds,uint64_t seed,
    uint32_t starts,uint64_t moves,const uint32_t *pads,const double *factors,
    size_t boosts,uint32_t escape,const uint32_t *components,const int64_t *halos,
    size_t count,uint32_t inflation,double demand,double density,double target,
    const uint32_t *hard_components,const int64_t *hard_nm,size_t hard_count) {
  return place_joint_impl(c,seconds,seed,starts,moves,pads,factors,boosts,escape,
      components,halos,count,inflation,demand,density,target,hard_components,hard_nm,hard_count);
}
const char *pcbdc_place_joint_frozen(pcbdc_candidate *c,double seconds,uint64_t seed,
    uint32_t starts,uint64_t moves,const uint32_t *pads,const double *factors,
    size_t boosts,uint32_t escape,const uint32_t *components,const int64_t *halos,
    size_t count,uint32_t inflation,double demand,double density,double target,
    const uint32_t *hard_components,const int64_t *hard_nm,size_t hard_count,
    const uint32_t *frozen_components,size_t frozen_count) {
  return place_joint_impl(c,seconds,seed,starts,moves,pads,factors,boosts,escape,
      components,halos,count,inflation,demand,density,target,hard_components,hard_nm,hard_count,
      frozen_components,frozen_count);
}
const char *pcbdc_joint_report(const pcbdc_candidate *c, uint32_t moves,
                            uint64_t seed) {
  return guard(
      [&] {
        require(c, "Null candidate");
        require(moves <= 10'000'000, "Joint benchmark move budget exceeded");
        JointEvaluator evaluator(c->value);
        response = evaluator.report(moves, seed);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_placement_report(const pcbdc_candidate *c) {
  return guard(
      [&] {
        require(c, "Null candidate");
        Candidate copy = c->value;
        PlacementEngine engine(copy, 30, 0);
        auto result = engine.audit();
        response = engine.report(result);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_placement_clusters(const pcbdc_candidate *c) {
  return guard(
      [&] {
        require(c, "Null candidate");
        Candidate copy = c->value;
        PlacementEngine engine(copy, 30, 0);
        response = engine.clusters_json();
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
}
