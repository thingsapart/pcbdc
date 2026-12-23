// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Joint placement objective: one number for a whole placement, updated incrementally as parts move.
//
// Included by placement.cpp after geometry.hpp. JointEvaluator is used by the annealer
// (PlacementEngine::anneal, cluster_move) and by pcbdc_joint_report.
//
// The objective is a weighted sum of: signal wire length (half-perimeter per net), declared
// relationships between pads (distance beyond a target), cohesion of placement groups, voltage
// drop and copper loss of each power tree at the narrowest widths that meet its limits, footprint
// density, and two optional spreading terms (route demand, bin density). Every term is an
// estimate that steers the search; none is an acceptance test. Units are millimetres and volts.
//
// Parts: passive_levers; JointBoost, JointWeights; then JointEvaluator:
//   state and constructor (builds nets, relationships, groups and power trees from the board);
//   place (pad positions of one part); the terms net_term, rel_term, group_term, pair_density,
//   tree_term, demand_of, bin_term with init_bins and bin_delta; set_demand; total and full
//   (recompute everything); delta and commit (one move); coarse (routing estimate); report.
#pragma once

#include "profile.hpp"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include "coarse.hpp"
#include <random>
#include <sstream>

namespace pcbdc::native {

// Option PASSIVE_LEVERS=1 turns on ownership in placement: a part's own support passives ride
// with it, and declared pin-to-pin relationships pull each passive toward the exact pin it
// serves. Off by default: it shortens decoupling distances but can leave the router less room
// around dense parts. The option is read once, at first use, for the life of the process.
inline bool passive_levers() {
  static const bool enabled = [] {
    const char *value = pcbdc::option("PASSIVE_LEVERS");
    return value && *value && *value != '0';
  }();
  return enabled;
}

// A pull between two pads strengthened or added by the caller (pcbdc_place_joint boost_pads),
// for example a power connection whose measured voltage drop was too high.
struct JointBoost {
  uint32_t a = 0, b = 0;
  double factor = 1;
};

struct JointWeights {
  double wirelength = 1, relationship = 1, cohesion = .01, power = 100,
         density = 1;
};

struct JointEvaluator {
  // ---- Terms of the objective and their cached values ----
  // Rel: one declared relationship between two pad sets. Group: parts that belong together.
  // Tree, Node, Load: one power tree with its currents and voltage limits.
  struct Rel {
    std::string kind;
    double target = -1, weight = 0;
    std::vector<uint32_t> a, b;
    // Orientation lever: the part's pads that are NOT the related pads. When
    // one of them is nearer the partner than the related pad, the part faces
    // the wrong way and pays the difference (two-pin decouplers/support).
    std::vector<uint32_t> others;
  };
  struct Group {
    std::string kind;
    double weight = 0;
    std::vector<uint32_t> members;
    double sx = 0, sy = 0, sq = 0;
  };
  struct Node {
    uint32_t pad = 0;
    int32_t parent = -1;
    double peak = 0, limit = -1, min_w = 0, max_w = 0;
    bool converter = false, reset = false;
  };
  struct Tree {
    std::string name;
    double rho = 0, rho_lb = 0;
    std::vector<Node> nodes;
  };
  struct Load {
    double estimate = 0, bound = 0;
  };

  const Candidate &candidate;
  const ir::Design *d;
  JointWeights weights;
  double thickness = 0;
  std::vector<pcbdc_pose> poses;
  std::vector<double> px, py, half_w, half_h;
  std::vector<uint8_t> movable;
  std::vector<std::vector<uint32_t>> net_pads, comp_nets, comp_rels,
      comp_groups, comp_trees;
  std::vector<double> net_cost, rel_cost, group_cost, tree_cost, net_weight;
  std::vector<Rel> rels;
  std::vector<Group> groups;
  std::vector<Tree> trees;
  std::vector<std::vector<Load>> loads;
  std::vector<double> width;  // synthesized widths, flattened per tree node
  std::vector<size_t> width_at;
  double density_cost = 0;
  // Route-demand term: a
  // part pays demand_weight x mm^2 of its body over tiles whose coarse routing
  // use/cap exceeds 0.7, by the excess. The map is a periodic snapshot
  // (set_demand), so parts slide off routing corridors into free space.
  double demand_weight = 0, demand_cost = 0, demand_tile = 1, demand_x0 = 0,
         demand_y0 = 0;
  int demand_nx = 0, demand_ny = 0;
  std::vector<double> demand_map, demand_part;
  // Bin density (even spreading, as in analytical placers such as RePlAce):
  // 2 mm bins over the outline; a bin's capacity is its area inside the board
  // (4x4 samples); every movable part adds its body rectangle area (fixed parts
  // are excluded: legality already keeps parts off them, and large fixed
  // modules would otherwise overfill bins they may legally share).
  // Cost: sum over bins of max(0, occupancy - target x capacity)^2 / capacity,
  // which pushes parts from dense bins toward all free space.
  double bin_weight = 0, bin_target = .7, bin_cost = 0, bin_size = 2, bin_x0 = 0,
         bin_y0 = 0;
  int bin_nx = 0, bin_ny = 0;
  std::vector<double> bin_cap, bin_occ;
  double loss_weight = 2;  // x power weight (100) = 200 objective units per W
  uint64_t lb_violations = 0;
  std::vector<double> length, euclid, sum, lambda, drop, bound;
  // With option PASSIVE_LEVERS: owned passives ride
  // with their owner. They are excluded from the spreading terms (bin density,
  // route demand) and from pairwise density against their owner and siblings,
  // so those terms stop pushing a decoupler away from the pin it serves.
  std::vector<uint32_t> owner_of;
  bool owned(uint32_t i) const { return !owner_of.empty() && owner_of[i] != UINT32_MAX; }
  bool related(uint32_t i, uint32_t j) const {
    if (owner_of.empty())
      return false;
    return owner_of[i] == j || owner_of[j] == i ||
           (owner_of[i] != UINT32_MAX && owner_of[i] == owner_of[j]);
  }

  // ---- Construction ----
  // Reads the board once: nets and their weights, relationships (declared and derived),
  // placement groups, power trees. Ends with full(), so every cached term is valid.
  explicit JointEvaluator(const Candidate &c, JointWeights w = {},
                          const std::vector<JointBoost> &boosts = {})
      : candidate(c), d(c.db->design), weights(w) {
    {
      const auto &prof = layout_profile();
      weights.wirelength *= prof.weight_wirelength;
      weights.relationship *= prof.weight_relationship;
      weights.cohesion *= prof.weight_cohesion;
      weights.density *= prof.weight_density;
    }
    const auto nc = d->components()->size(), np = d->pads()->size(),
               nn = d->nets()->size();
    poses.resize(nc);
    px.resize(np);
    py.resize(np);
    half_w.resize(nc);
    half_h.resize(nc);
    movable.resize(nc);
    comp_nets.resize(nc);
    comp_rels.resize(nc);
    comp_groups.resize(nc);
    comp_trees.resize(nc);
    for (auto layer : *d->layers())
      thickness = std::max(thickness, double(layer->copper_thickness_nm()) * 1e-9);
    if (passive_levers())
      owner_of.assign(nc, UINT32_MAX);
    if (auto list = d->ownership(); list && passive_levers())
      for (auto o : *list)
        owner_of[o->member()] = o->owner();
    // Ownership derived from partners, by the same rule as PlacementEngine; change both together.
    if (auto list = d->relationships(); list && passive_levers())
      for (auto r : *list) {
        if (!r->b() || r->a()->component() < 0 || r->b()->component() < 0 ||
            r->a()->component() == r->b()->component())
          continue;
        const auto kind = r->kind()->str();
        if (kind != "decouples" && kind != "support" && kind != "protects" &&
            kind != "terminates" && kind != "timing")
          continue;
        const auto a = uint32_t(r->a()->component());
        if (owner_of[a] == UINT32_MAX && d->components()->Get(a)->pad_count() <= 4)
          owner_of[a] = uint32_t(r->b()->component());
      }
    std::vector<uint8_t> reference(nn);
    for (auto layer : *d->layers())
      if (layer->reference_net() >= 0)
        reference[uint32_t(layer->reference_net())] = 1;
    if (auto planes = d->planes())
      for (auto plane : *planes)
        reference[plane->net()] = 1;
    net_pads.resize(nn);
    for (uint32_t p = 0; p < np; ++p) {
      const auto net = d->pads()->Get(p)->net();
      if (net >= 0)
        net_pads[uint32_t(net)].push_back(p);
    }
    net_weight.assign(nn, 0);
    for (uint32_t n = 0; n < nn; ++n) {
      if (reference[n] || net_pads[n].size() < 2)
        continue;
      net_weight[n] = 1;
      std::vector<uint32_t> owners;
      for (auto p : net_pads[n])
        owners.push_back(d->pads()->Get(p)->component());
      std::sort(owners.begin(), owners.end());
      owners.erase(std::unique(owners.begin(), owners.end()), owners.end());
      for (auto o : owners)
        comp_nets[o].push_back(n);
    }
    for (uint32_t i = 0; i < nc; ++i) {
      auto c = d->components()->Get(i);
      movable[i] = c->domain()->kind() != ir::DomainKind::Fixed;
      poses[i] = candidate.pose(i);
      Bounds b{};
      bool first = true;
      for (auto contour : *c->courtyard())
        for (auto v : *contour->vertices()) {
          const Bounds point{v->x(), v->y(), v->x(), v->y()};
          if (first) {
            b = point;
            first = false;
          }
          b.merge(point);
        }
      half_w[i] = std::max(.25, double(b.x2 - b.x1) / 2e6);
      half_h[i] = std::max(.25, double(b.y2 - b.y1) / 2e6);
      place(i, poses[i]);
    }
    if (auto list = d->relationships())
      for (auto r : *list) {
        Rel rel{r->kind()->str(),
                r->target_nm() < 0 ? -1.0 : double(r->target_nm()) / 1e6,
                r->weight(),
                {r->a()->pads()->begin(), r->a()->pads()->end()},
                {},
                {}};
        if (r->b())
          rel.b.assign(r->b()->pads()->begin(), r->b()->pads()->end());
        if (rel.b.empty())
          continue;
        if (passive_levers() && r->a()->component() >= 0 &&
            (rel.kind == "decouples" || rel.kind == "support")) {
          auto c = d->components()->Get(uint32_t(r->a()->component()));
          for (uint32_t p = c->first_pad(); p < c->first_pad() + c->pad_count(); ++p)
            if (std::find(rel.a.begin(), rel.a.end(), p) == rel.a.end() &&
                d->pads()->Get(p)->net() >= 0)
              rel.others.push_back(p);
        }
        const auto id = uint32_t(rels.size());
        std::vector<uint32_t> owners;
        for (auto p : rel.a)
          owners.push_back(d->pads()->Get(p)->component());
        for (auto p : rel.b)
          owners.push_back(d->pads()->Get(p)->component());
        std::sort(owners.begin(), owners.end());
        owners.erase(std::unique(owners.begin(), owners.end()), owners.end());
        for (auto o : owners)
          comp_rels[o].push_back(id);
        rels.push_back(std::move(rel));
      }
    // Pretty factor: chained passives (two 2-pad parts sharing a signal net)
    // pay for lateral offset between their axes, so series/parallel chains
    // line up end to end.
    if (layout_profile().factor(layout_profile().w_chain) > 0) {
      std::vector<std::vector<uint32_t>> by_net(nn);
      for (uint32_t i = 0; i < nc; ++i) {
        auto c = d->components()->Get(i);
        if (c->pad_count() != 2 || c->domain()->kind() != ir::DomainKind::Region)
          continue;
        for (uint32_t p = c->first_pad(); p < c->first_pad() + 2; ++p) {
          const auto n = d->pads()->Get(p)->net();
          if (n >= 0 && !reference[uint32_t(n)])
            by_net[uint32_t(n)].push_back(i);
        }
      }
      const double w = layout_profile().factor(layout_profile().w_chain);
      for (uint32_t n = 0; n < nn; ++n) {
        auto &parts = by_net[n];
        std::sort(parts.begin(), parts.end());
        parts.erase(std::unique(parts.begin(), parts.end()), parts.end());
        if (parts.size() < 2 || parts.size() > 4)
          continue;
        for (size_t x = 0; x < parts.size(); ++x)
          for (size_t y = x + 1; y < parts.size(); ++y) {
            Rel rel{"chain", -1, w, {}, {}, {}};
            auto a = d->components()->Get(parts[x]), b = d->components()->Get(parts[y]);
            rel.a = {a->first_pad(), a->first_pad() + 1};
            rel.b = {b->first_pad(), b->first_pad() + 1};
            const auto id = uint32_t(rels.size());
            comp_rels[parts[x]].push_back(id);
            comp_rels[parts[y]].push_back(id);
            rels.push_back(std::move(rel));
          }
      }
    }
    if (auto list = d->placement_groups())
      for (auto g : *list) {
        const auto kind = g->kind()->str();
        // module: a label a board author gave to a block; it may be broad, so it pulls weakly.
        // functional: an authored Board.functional_group() - parts that belong together beyond their pin relations
        // (a regulator with its capacitors and its load); best effort, 20x an inferred circuit group.
        const double weight = kind == "module" ? .1 : kind == "bank" ? 2 : kind == "functional" ? 20 : 1;
        Group group{kind, weight, {g->components()->begin(), g->components()->end()}};
        if (group.members.size() < 2)
          continue;
        for (auto m : group.members)
          comp_groups[m].push_back(uint32_t(groups.size()));
        groups.push_back(std::move(group));
      }
    if (auto list = d->power_trees())
      for (auto t : *list) {
        Tree tree{t->name()->str(),
                  1.7241e-8 * (1 + .00393 * (t->max_c() - 20)),
                  1.7241e-8 * (1 + .00393 * (t->ambient_c() - 20)),
                  {}};
        std::vector<uint32_t> owners;
        for (auto n : *t->nodes()) {
          const auto net = d->pads()->Get(n->pad())->net();
          Node node{n->pad(), n->parent(), n->peak_a(), n->limit_v(), 0, 0,
                    n->converter(), n->voltage_change()};
          if (net >= 0) {
            auto policy = d->nets()->Get(uint32_t(net));
            node.min_w = double(policy->width_nm()) * 1e-9;
            node.max_w = double(std::max(policy->width_nm(),
                                         policy->preferred_width_nm())) * 1e-9;
          }
          tree.nodes.push_back(node);
          owners.push_back(d->pads()->Get(n->pad())->component());
        }
        std::sort(owners.begin(), owners.end());
        owners.erase(std::unique(owners.begin(), owners.end()), owners.end());
        for (auto o : owners)
          comp_trees[o].push_back(uint32_t(trees.size()));
        width_at.push_back(width.size());
        width.resize(width.size() + tree.nodes.size());
        loads.emplace_back(tree.nodes.size());
        trees.push_back(std::move(tree));
      }
    for (const auto &boost : boosts) {
      bool found = false;
      for (auto &rel : rels) {
        auto has = [](const std::vector<uint32_t> &v, uint32_t p) {
          return std::find(v.begin(), v.end(), p) != v.end();
        };
        if ((has(rel.a, boost.a) && has(rel.b, boost.b)) ||
            (has(rel.a, boost.b) && has(rel.b, boost.a))) {
          rel.weight *= boost.factor;
          found = true;
        }
      }
      if (!found) {
        const auto id = uint32_t(rels.size());
        rels.push_back({"power_path", 3.0, boost.factor, {boost.a}, {boost.b}, {}});
        for (auto p : {boost.a, boost.b})
          comp_rels[d->pads()->Get(p)->component()].push_back(id);
      }
    }
    full();
  }

  // ---- One value per term ----
  // place() updates the pad positions of one part; each *_term function computes one term from
  // the current positions. Nothing here touches the cached sums.
  void place(uint32_t i, const pcbdc_pose &pose) {
    poses[i] = pose;
    auto c = d->components()->Get(i);
    const auto &local = candidate.db->variants[i].at(pose.angle_udeg)->local;
    for (uint32_t j = 0; j < c->pad_count(); ++j) {
      px[c->first_pad() + j] = double(pose.x + local[j].x) / 1e6;
      py[c->first_pad() + j] = double(pose.y + local[j].y) / 1e6;
    }
  }
  double center_x(uint32_t i) const { return double(poses[i].x) / 1e6; }
  double center_y(uint32_t i) const { return double(poses[i].y) / 1e6; }

  double net_term(uint32_t n) const {
    double lx = 1e300, hx = -1e300, ly = 1e300, hy = -1e300;
    for (auto p : net_pads[n]) {
      lx = std::min(lx, px[p]);
      hx = std::max(hx, px[p]);
      ly = std::min(ly, py[p]);
      hy = std::max(hy, py[p]);
    }
    return net_weight[n] * (hx - lx + hy - ly);
  }
  double rel_term(const Rel &r) const {
    if (r.kind == "chain") {
      // Lateral offset of each part's centre from the other's axis.
      const double ax = px[r.a[0]], ay = py[r.a[0]], bx = px[r.b[0]], by = py[r.b[0]];
      const double adx = px[r.a[1]] - ax, ady = py[r.a[1]] - ay, bdx = px[r.b[1]] - bx, bdy = py[r.b[1]] - by;
      const double al = std::hypot(adx, ady), bl = std::hypot(bdx, bdy);
      if (al < 1 || bl < 1)
        return 0;
      const double amx = ax + adx / 2, amy = ay + ady / 2, bmx = bx + bdx / 2, bmy = by + bdy / 2;
      const double off_b = std::abs((bmx - amx) * ady - (bmy - amy) * adx) / al;
      const double off_a = std::abs((amx - bmx) * bdy - (amy - bmy) * bdx) / bl;
      return r.weight * (off_a + off_b);
    }
    double best = 1e300;
    for (auto a : r.a)
      for (auto b : r.b)
        best = std::min(best, std::hypot(px[a] - px[b], py[a] - py[b]));
    double cost;
    if (r.target < 0)
      cost = r.weight * best;
    else {
      const double over = std::max(0.0, best - r.target);
      cost = r.weight * over * over;
    }
    if (!r.others.empty()) {
      double other = 1e300;
      for (auto a : r.others)
        for (auto b : r.b)
          other = std::min(other, std::hypot(px[a] - px[b], py[a] - py[b]));
      if (other < best)
        cost += 2 * r.weight * (best - other);
    }
    return cost;
  }
  void group_sums(Group &g) const {
    g.sx = g.sy = g.sq = 0;
    for (auto m : g.members) {
      const double x = center_x(m), y = center_y(m);
      g.sx += x;
      g.sy += y;
      g.sq += x * x + y * y;
    }
  }
  static double group_term(double weight, size_t n, double sx, double sy, double sq) {
    return weight * std::max(0.0, sq - (sx * sx + sy * sy) / double(n));
  }
  static double group_term(const Group &g) {
    return group_term(g.weight, g.members.size(), g.sx, g.sy, g.sq);
  }
  double pair_density(uint32_t i, uint32_t j) const {
    if (poses[i].bottom != poses[j].bottom || related(i, j))
      return 0;
    const double sx = half_w[i] + half_w[j], sy = half_h[i] + half_h[j];
    const double dx = center_x(i) - center_x(j), dy = center_y(i) - center_y(j);
    const double e = (dx * dx / (sx * sx) + dy * dy / (sy * sy)) / 2;
    return e > 18 ? 0 : 2 * std::exp(-e);
  }
  double density_of(uint32_t i) const {
    double total = 0;
    for (uint32_t j = 0; j < poses.size(); ++j)
      if (j != i)
        total += pair_density(i, j);
    return total;
  }
  // Per-tree drop estimate and bound. Widths: on each load path the
  // minimum-copper widths meeting the limit are w_e = lambda sqrt(I_e) with
  // lambda = rho sum(sqrt(I_e) L_e) / (t V); an edge takes the largest lambda of
  // the limited loads below it, clamped to the net's [width, preferred] range.
  double tree_term(uint32_t t, bool record = false) {
    auto &tree = trees[t];
    const auto n = tree.nodes.size();
    // Reused scratch: no allocation on the incremental path.
    for (auto *v : {&length, &euclid, &sum, &lambda, &drop, &bound})
      v->assign(n, 0.0);
    for (size_t k = 0; k < n; ++k) {
      const auto &node = tree.nodes[k];
      if (node.parent < 0 || node.converter)
        continue;
      const auto a = node.pad, b = tree.nodes[size_t(node.parent)].pad;
      // Routed legs detour; 1.2x Manhattan is the planning estimate.
      length[k] = 1.2 * (std::abs(px[a] - px[b]) + std::abs(py[a] - py[b])) * 1e-3;
      euclid[k] = std::hypot(px[a] - px[b], py[a] - py[b]) * 1e-3;
    }
    for (size_t k = 0; k < n; ++k) {
      const auto &node = tree.nodes[k];
      const double up = node.parent < 0 || node.reset ? 0 : sum[size_t(node.parent)];
      sum[k] = up + std::sqrt(node.peak) * length[k];
      if (node.limit > 0)
        lambda[k] = tree.rho * sum[k] / (thickness * node.limit);
    }
    for (size_t k = n; k-- > 0;) {
      const auto &node = tree.nodes[k];
      if (node.parent >= 0 && !node.reset)
        lambda[size_t(node.parent)] = std::max(lambda[size_t(node.parent)], lambda[k]);
    }
    double cost = 0;
    for (size_t k = 0; k < n; ++k) {
      const auto &node = tree.nodes[k];
      const bool copper = node.parent >= 0 && !node.converter;
      double w = node.max_w;
      if (copper && node.max_w > 0) {
        w = lambda[k] > 0 ? std::clamp(lambda[k] * std::sqrt(node.peak), node.min_w, node.max_w)
                          : node.max_w;
      }
      const double up = node.parent < 0 || node.reset ? 0 : drop[size_t(node.parent)];
      const double up_bound = node.parent < 0 || node.reset ? 0 : bound[size_t(node.parent)];
      // Per-leg overhead: two soldered pad ends (~rho*1.4/t each) and one via.
      const double leg = copper && w > 0
                             ? tree.rho * length[k] / (w * thickness) +
                                   2 * tree.rho * 1.4 / thickness + 7e-3
                             : 0;
      drop[k] = up + node.peak * leg;
      // I^2 R copper loss (W) keeps high-current legs short even within limits.
      cost += loss_weight * node.peak * node.peak * leg;
      bound[k] = up_bound + (copper && node.max_w > 0
                                 ? tree.rho_lb * node.peak * euclid[k] / (node.max_w * thickness)
                                 : 0);
      if (node.limit > 0) {
        const double over = std::max(0.0, drop[k] / node.limit - 1);
        cost += over * over;
      }
      if (record) {
        width[width_at[t] + k] = copper ? w : 0;
        loads[t][k] = {drop[k], bound[k]};
      }
    }
    return cost;
  }

  double demand_of(uint32_t i) const {
    if (demand_map.empty() || !movable[i] || owned(i))
      return 0;
    const bool turned = (poses[i].angle_udeg / 90'000'000) % 2 != 0;
    const double hw = turned ? half_h[i] : half_w[i], hh = turned ? half_w[i] : half_h[i];
    const double x1 = center_x(i) - hw, x2 = center_x(i) + hw, y1 = center_y(i) - hh,
                 y2 = center_y(i) + hh;
    const int a = std::max(0, int((x1 - demand_x0) / demand_tile)),
              b = std::min(demand_nx - 1, int((x2 - demand_x0) / demand_tile)),
              c = std::max(0, int((y1 - demand_y0) / demand_tile)),
              e = std::min(demand_ny - 1, int((y2 - demand_y0) / demand_tile));
    double total = 0;
    for (int y = c; y <= e; ++y)
      for (int x = a; x <= b; ++x) {
        const double tx = demand_x0 + x * demand_tile, ty = demand_y0 + y * demand_tile;
        const double ox = std::min(x2, tx + demand_tile) - std::max(x1, tx),
                     oy = std::min(y2, ty + demand_tile) - std::max(y1, ty);
        if (ox > 0 && oy > 0)
          total += ox * oy * demand_map[size_t(y) * size_t(demand_nx) + size_t(x)];
      }
    return total;
  }
  std::array<double, 4> body(uint32_t i, const pcbdc_pose &pose) const {
    const bool turned = (pose.angle_udeg / 90'000'000) % 2 != 0;
    const double hw = turned ? half_h[i] : half_w[i], hh = turned ? half_w[i] : half_h[i];
    const double x = double(pose.x) / 1e6, y = double(pose.y) / 1e6;
    return {x - hw, y - hh, x + hw, y + hh};
  }
  template <class F> void bins_under(const std::array<double, 4> &r, F f) const {
    const int a = std::max(0, int((r[0] - bin_x0) / bin_size)),
              b = std::min(bin_nx - 1, int((r[2] - bin_x0) / bin_size)),
              c = std::max(0, int((r[1] - bin_y0) / bin_size)),
              e = std::min(bin_ny - 1, int((r[3] - bin_y0) / bin_size));
    for (int y = c; y <= e; ++y)
      for (int x = a; x <= b; ++x) {
        const double tx = bin_x0 + x * bin_size, ty = bin_y0 + y * bin_size;
        const double ox = std::min(r[2], tx + bin_size) - std::max(r[0], tx),
                     oy = std::min(r[3], ty + bin_size) - std::max(r[1], ty);
        if (ox > 0 && oy > 0)
          f(size_t(y) * size_t(bin_nx) + size_t(x), ox * oy);
      }
  }
  double bin_term(size_t b) const {
    const double over = bin_occ[b] - bin_target * bin_cap[b];
    return over > 0 ? over * over / std::max(bin_cap[b], .04) : 0;
  }
  void init_bins(double weight, double target) {
    bin_weight = weight, bin_target = target;
    std::vector<std::pair<double, double>> outer;
    for (auto v : *d->outline()->vertices())
      outer.push_back({double(v->x()) / 1e6, double(v->y()) / 1e6});
    double minx = 1e300, miny = 1e300, maxx = -1e300, maxy = -1e300;
    for (auto [x, y] : outer)
      minx = std::min(minx, x), miny = std::min(miny, y), maxx = std::max(maxx, x),
      maxy = std::max(maxy, y);
    bin_x0 = minx, bin_y0 = miny;
    bin_nx = std::max(1, int(std::ceil((maxx - minx) / bin_size)));
    bin_ny = std::max(1, int(std::ceil((maxy - miny) / bin_size)));
    auto inside = [&](double x, double y) {
      bool in = false;
      for (size_t k = 0, j = outer.size() - 1; k < outer.size(); j = k++)
        if ((outer[k].second > y) != (outer[j].second > y) &&
            x < (outer[j].first - outer[k].first) * (y - outer[k].second) /
                        (outer[j].second - outer[k].second) +
                    outer[k].first)
          in = !in;
      return in;
    };
    bin_cap.assign(size_t(bin_nx) * size_t(bin_ny), 0);
    for (int y = 0; y < bin_ny; ++y)
      for (int x = 0; x < bin_nx; ++x) {
        int hits = 0;
        for (int sy = 0; sy < 4; ++sy)
          for (int sx = 0; sx < 4; ++sx)
            hits += inside(bin_x0 + (x + (sx + .5) / 4) * bin_size,
                           bin_y0 + (y + (sy + .5) / 4) * bin_size);
        bin_cap[size_t(y) * size_t(bin_nx) + size_t(x)] = hits / 16.0 * bin_size * bin_size;
      }
    bin_occ.assign(bin_cap.size(), 0);
    for (uint32_t i = 0; i < poses.size(); ++i)
      if (movable[i] && !owned(i))
        bins_under(body(i, poses[i]), [&](size_t b, double area) { bin_occ[b] += area; });
    bin_cost = 0;
    for (size_t b = 0; b < bin_cap.size(); ++b)
      bin_cost += bin_term(b);
  }
  // Exact bin-cost change for moving i from its pose to `to`; state restored.
  double bin_delta(uint32_t i, const pcbdc_pose &to) {
    if (bin_cap.empty())
      return 0;
    std::vector<size_t> touched;
    const auto from_body = body(i, poses[i]), to_body = body(i, to);
    bins_under(from_body, [&](size_t b, double) { touched.push_back(b); });
    bins_under(to_body, [&](size_t b, double) { touched.push_back(b); });
    std::sort(touched.begin(), touched.end());
    touched.erase(std::unique(touched.begin(), touched.end()), touched.end());
    double before = 0, after = 0;
    for (auto b : touched)
      before += bin_term(b);
    bins_under(from_body, [&](size_t b, double area) { bin_occ[b] -= area; });
    bins_under(to_body, [&](size_t b, double area) { bin_occ[b] += area; });
    for (auto b : touched)
      after += bin_term(b);
    bins_under(to_body, [&](size_t b, double area) { bin_occ[b] -= area; });
    bins_under(from_body, [&](size_t b, double area) { bin_occ[b] += area; });
    return after - before;
  }
  void set_demand(const CoarseRouter &router) {
    demand_tile = router.tile, demand_x0 = router.x0, demand_y0 = router.y0;
    demand_nx = router.nx, demand_ny = router.ny;
    demand_map.assign(size_t(demand_nx) * size_t(demand_ny), 0);
    for (size_t t = 0; t < demand_map.size(); ++t)
      for (auto [use, cap] : {std::pair{router.use_h[t], router.cap_h[t]},
                              std::pair{router.use_v[t], router.cap_v[t]}})
        demand_map[t] = std::max(demand_map[t],
                                 cap > 0 ? std::max(0.0, use / cap - .7) : use > 0 ? 1.0 : 0.0);
    demand_part.assign(poses.size(), 0);
    demand_cost = 0;
    for (uint32_t i = 0; i < poses.size(); ++i)
      demand_cost += demand_part[i] = demand_of(i);
  }

  // ---- Whole objective and incremental moves ----
  // total() adds the cached terms; full() recomputes all of them. delta() returns the change a
  // move would cause and leaves the state as it was; commit() applies the move.
  double total() const {
    double s = demand_weight * demand_cost + bin_weight * bin_cost;
    for (auto v : net_cost) s += weights.wirelength * v;
    for (auto v : rel_cost) s += weights.relationship * v;
    for (auto v : group_cost) s += weights.cohesion * v;
    for (auto v : tree_cost) s += weights.power * v;
    return s + weights.density * density_cost;
  }
  void full() {
    net_cost.assign(net_pads.size(), 0);
    for (uint32_t n = 0; n < net_pads.size(); ++n)
      if (net_weight[n])
        net_cost[n] = net_term(n);
    rel_cost.resize(rels.size());
    for (size_t r = 0; r < rels.size(); ++r)
      rel_cost[r] = rel_term(rels[r]);
    group_cost.resize(groups.size());
    for (size_t g = 0; g < groups.size(); ++g) {
      group_sums(groups[g]);
      group_cost[g] = group_term(groups[g]);
    }
    tree_cost.resize(trees.size());
    lb_violations = 0;
    for (uint32_t t = 0; t < trees.size(); ++t) {
      tree_cost[t] = tree_term(t, true);
      for (size_t k = 0; k < trees[t].nodes.size(); ++k)
        if (trees[t].nodes[k].limit > 0 && loads[t][k].bound > trees[t].nodes[k].limit)
          ++lb_violations;
    }
    density_cost = 0;
    for (uint32_t i = 0; i < poses.size(); ++i)
      for (uint32_t j = 0; j < i; ++j)
        density_cost += pair_density(i, j);
  }
  // Objective change if component i moves to pose; state is restored.
  double delta(uint32_t i, const pcbdc_pose &pose) {
    const double bins = bin_weight > 0 && !owned(i) ? bin_weight * bin_delta(i, pose) : 0;
    const auto old = poses[i];
    double before = weights.density * density_of(i) +
                    (demand_part.empty() ? 0 : demand_weight * demand_part[i]),
           after = 0;
    for (auto n : comp_nets[i]) before += weights.wirelength * net_cost[n];
    for (auto r : comp_rels[i]) before += weights.relationship * rel_cost[r];
    for (auto g : comp_groups[i]) before += weights.cohesion * group_cost[g];
    for (auto t : comp_trees[i]) before += weights.power * tree_cost[t];
    place(i, pose);
    after += weights.density * density_of(i);
    if (!demand_part.empty())
      after += demand_weight * demand_of(i);
    for (auto n : comp_nets[i]) after += weights.wirelength * net_term(n);
    for (auto r : comp_rels[i]) after += weights.relationship * rel_term(rels[r]);
    const double ox = double(old.x) / 1e6, oy = double(old.y) / 1e6,
                 nx = center_x(i), ny = center_y(i);
    for (auto g : comp_groups[i]) {
      const auto &group = groups[g];
      after += weights.cohesion *
               group_term(group.weight, group.members.size(), group.sx + nx - ox,
                          group.sy + ny - oy,
                          group.sq + nx * nx + ny * ny - ox * ox - oy * oy);
    }
    for (auto t : comp_trees[i]) after += weights.power * tree_term(t);
    place(i, old);
    return after - before + bins;
  }
  void commit(uint32_t i, const pcbdc_pose &pose) {
    const double ox = center_x(i), oy = center_y(i);
    if (!bin_cap.empty() && !owned(i)) {
      bin_cost += bin_delta(i, pose);
      bins_under(body(i, poses[i]), [&](size_t b, double area) { bin_occ[b] -= area; });
      bins_under(body(i, pose), [&](size_t b, double area) { bin_occ[b] += area; });
    }
    density_cost -= density_of(i);
    place(i, pose);
    density_cost += density_of(i);
    if (!demand_part.empty()) {
      demand_cost -= demand_part[i];
      demand_cost += demand_part[i] = demand_of(i);
    }
    for (auto n : comp_nets[i]) net_cost[n] = net_term(n);
    for (auto r : comp_rels[i]) rel_cost[r] = rel_term(rels[r]);
    const double nx = center_x(i), ny = center_y(i);
    for (auto g : comp_groups[i]) {
      auto &group = groups[g];
      group.sx += nx - ox;
      group.sy += ny - oy;
      group.sq += nx * nx + ny * ny - ox * ox - oy * oy;
      group_cost[g] = group_term(group);
    }
    for (auto t : comp_trees[i]) tree_cost[t] = tree_term(t, true);
  }

  // ---- Routing estimate and report ----
  // Coarse routing estimate (coarse.hpp) at the current poses; feedback for placement only.
  CoarseRouter coarse() const {
    CoarseRouter router;
    double minx = 1e300, miny = 1e300, maxx = -1e300, maxy = -1e300;
    for (auto v : *d->outline()->vertices()) {
      minx = std::min(minx, double(v->x()) / 1e6);
      maxx = std::max(maxx, double(v->x()) / 1e6);
      miny = std::min(miny, double(v->y()) / 1e6);
      maxy = std::max(maxy, double(v->y()) / 1e6);
    }
    int layers = 0;
    for (auto layer : *d->layers())
      layers += layer->routing();
    const double clearance = double(d->rules()->clearance_nm()) / 1e6,
                 lane = double(d->rules()->track_width_nm()) / 1e6 + clearance;
    std::vector<std::array<double, 4>> pads;
    for (uint32_t p = 0; p < px.size(); ++p) {
      auto size = d->pads()->Get(p)->size();
      pads.push_back({px[p], py[p], size ? double(size->x()) / 2e6 : .1,
                      size ? double(size->y()) / 2e6 : .1});
    }
    std::vector<std::pair<std::vector<std::pair<double, double>>, double>> nets;
    for (uint32_t n = 0; n < net_pads.size(); ++n) {
      if (!net_weight[n])
        continue;
      std::vector<std::pair<double, double>> points;
      for (auto p : net_pads[n])
        points.push_back({px[p], py[p]});
      const auto policy = d->nets()->Get(n);
      nets.push_back({points, (double(policy->preferred_width_nm()) / 1e6 + clearance) / lane});
    }
    router.build(minx, miny, maxx, maxy, std::max(1, layers), lane, pads, nets);
    return router;
  }

  std::string report(uint32_t moves, uint64_t seed) {
    using clock = std::chrono::steady_clock;
    auto t0 = clock::now();
    const uint32_t repeats = 20;
    for (uint32_t k = 0; k < repeats; ++k)
      full();
    const double full_s = std::chrono::duration<double>(clock::now() - t0).count() / repeats;
    std::vector<uint32_t> free;
    for (uint32_t i = 0; i < poses.size(); ++i)
      if (movable[i])
        free.push_back(i);
    std::mt19937_64 random(seed);
    double delta_s = 0, max_error = 0;
    uint64_t evaluated = 0, committed = 0;
    if (!free.empty()) {
      std::uniform_int_distribution<size_t> pick(0, free.size() - 1);
      std::uniform_int_distribution<int64_t> step(-1'000'000, 1'000'000);
      const auto saved = poses;
      t0 = clock::now();
      double predicted = 0;
      for (uint32_t m = 0; m < moves; ++m) {
        const auto i = free[pick(random)];
        auto pose = poses[i];
        pose.x += step(random);
        pose.y += step(random);
        const double change = delta(i, pose);
        ++evaluated;
        if (m % 64 == 0) {
          // Periodic exactness audit against a full recompute.
          const double before = total();
          commit(i, pose);
          ++committed;
          predicted = before + change;
          const double incremental = total();
          full();
          max_error = std::max({max_error, std::abs(total() - predicted),
                                std::abs(total() - incremental)});
        }
      }
      delta_s = std::chrono::duration<double>(clock::now() - t0).count();
      for (uint32_t i = 0; i < poses.size(); ++i)
        place(i, saved[i]);
      full();
    }
    double wl = 0, rel = 0, coh = 0, pow = 0;
    for (auto v : net_cost) wl += v;
    for (auto v : rel_cost) rel += v;
    for (auto v : group_cost) coh += v;
    for (auto v : tree_cost) pow += v;
    std::ostringstream out;
    out.precision(9);
    out << "{\"kind\":\"joint-objective-v1\",\"total\":" << total()
        << ",\"terms\":{\"wirelength_mm\":" << wl << ",\"relationship\":" << rel
        << ",\"cohesion_mm2\":" << coh << ",\"power\":" << pow
        << ",\"density\":" << density_cost << "},\"weights\":{\"wirelength\":"
        << weights.wirelength << ",\"relationship\":" << weights.relationship
        << ",\"cohesion\":" << weights.cohesion << ",\"power\":" << weights.power
        << ",\"density\":" << weights.density << "},\"counts\":{\"nets\":"
        << std::count_if(net_weight.begin(), net_weight.end(), [](double w) { return w > 0; })
        << ",\"relationships\":" << rels.size() << ",\"groups\":" << groups.size()
        << ",\"power_trees\":" << trees.size()
        << "},\"coarse\":" << coarse().json()
        << ",\"minimum_drop_violations\":" << lb_violations
        << ",\"timing\":{\"full_s\":" << full_s << ",\"incremental_moves\":" << evaluated
        << ",\"incremental_s_per_move\":" << (evaluated ? delta_s / evaluated : 0)
        << ",\"audited_commits\":" << committed << ",\"max_abs_error\":" << max_error
        << "},\"loads\":[";
    bool first = true;
    for (uint32_t t = 0; t < trees.size(); ++t)
      for (size_t k = 0; k < trees[t].nodes.size(); ++k) {
        const auto &node = trees[t].nodes[k];
        if (node.limit <= 0)
          continue;
        out << (first ? "" : ",") << "{\"tree\":\"" << trees[t].name << "\",\"pad\":" << node.pad
            << ",\"limit_v\":" << node.limit << ",\"estimate_v\":" << loads[t][k].estimate
            << ",\"single_trunk_lower_bound_v\":" << loads[t][k].bound
            << ",\"incoming_width_mm\":" << width[width_at[t] + k] * 1e3 << "}";
        first = false;
      }
    out << "],\"scope\":\"Search estimates over Manhattan lengths and synthesized "
           "widths; the lower bound assumes one trunk per branch no wider than the "
           "net's preferred width on the thickest layer at ambient resistivity. Not "
           "an acceptance metric.\"}";
    return out.str();
  }
};

} // namespace pcbdc::native
