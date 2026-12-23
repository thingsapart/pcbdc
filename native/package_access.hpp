// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// Package access: a checked way out of its package for every pad, before nets are routed.
//
// Not a standalone header. router.cpp includes it after packages.hpp, inside namespace
// pcbdc::native: it uses Evaluator and its clearance test, RouteState, audit_connectivity and
// namespace package. It includes package_access_conflict.hpp inside struct Work and
// package_access_feedback.hpp inside the second namespace package_access block.
//
// For each pad of a net with at least two pads, the search (Work) finds either a path that
// already exists in the copper to another component's pad (RetainedPaths), or a finite set of
// new choices: a short straight track ("channel") out of the pad field, optionally ending in a
// via, a declared fanout pattern, or a tap into the pad's plane. Every choice is tested with
// the exact clearance rules when it is offered. A selection step then picks one choice per pad
// such that the chosen copper is legal together. realize() lays the selection; the laid escapes
// are owned by the access state (PackageAccessState), so later steps know they may be replaced,
// and each pad's access is recorded as a witness: the path that proves it.
//
// Parts, in order:
//   1. Data: Choice, Failure, Terminal
//   2. RetainedPaths: access through copper that already exists (initialize, retained)
//   3. Work, the search:
//        setup and offering a choice (fanout_extra, price_guides, commit, make, outside, offer)
//        generating choices (declared_fanout, generate, finalize, local_refine)
//        selecting one per pad (compatible, next_domain, greedy_seed, solve, select_compiled)
//        optional refinements (refine_transition_banks; conflict_route and refine_conflicts
//          from package_access_conflict.hpp)
//        run and report
//   4. Stored state: AccessPathObject, AccessWitness, PackageAccessState
//   5. Operations on a candidate: capture_escapes, identity, validate, realize, feedback
//      (package_access_feedback.hpp), negotiate
//   6. The functions declared in engine.hpp: access_identity, access_validate,
//      access_routing_change, save_access, restore_access, access_report,
//      existing_access_ports, protected_access_copper
// ---- Part 1: data ----
// Choice: one candidate access for a pad (its copper, the channel piece, cost, plane if a tap).
// Failure: a choice that was refused, with the reason. Terminal: one pad with its choices.
namespace package_access {
struct Choice {
  std::string pattern;
  std::vector<pcbdc_copper> copper;
  pcbdc_copper channel{};
  double cost = 0;
  int32_t plane = -1;
  uint32_t guide_conflicts = 0;
  double guide_distance_nm = 0;
};
struct Failure {
  Choice choice;
  std::string kind;
  uint32_t object = none;
};
struct Terminal {
  uint32_t pad = none, target = none;
  int32_t plane = -1;
  std::string kind = "uncovered";
  std::vector<uint32_t> path;
  std::vector<Choice> choices;
  std::vector<Failure> failures;
  int32_t selected = -1;
  std::string local_status = "not-invoked";
  uint64_t local_expansions = 0;
  uint32_t local_targets = 0;
  int64_t local_grid_nm = 0;
};
// ---- Part 2: RetainedPaths ----
// Finds, in the contact graph of the existing copper, a path from a pad to a pad of another
// component or to its plane. A pad with such a path needs no new escape.
struct RetainedPaths {
  const Candidate &c;
  std::vector<std::vector<uint32_t>> edges;
  std::vector<uint32_t> seen, previous;
  uint32_t generation = 0;
  explicit RetainedPaths(const Candidate &input) : c(input) {}
  void initialize() {
    std::vector<std::pair<uint32_t, uint32_t>> forest;
    auto graph = audit_connectivity(c, *c.routing, false, nullptr, &forest);
    require(graph->verified, "Incomplete retained access contact graph");
    edges.resize(graph->components.size());
    seen.resize(edges.size());
    previous.resize(edges.size());
    for (auto [a, b] : forest) {
      edges[a].push_back(b);
      edges[b].push_back(a);
    }
  }
  bool plane_at(uint32_t plane, pcbdc_point point) const {
    auto z = c.db->design->planes()->Get(plane);
    if (!geo::polygon_inside(geo::point(point), geo::loop(z->outline())))
      return false;
    for (auto hole : *z->holes())
      if (geo::polygon_inside(geo::point(point), geo::loop(hole)))
        return false;
    return true;
  }
  int32_t plane_vertex(uint32_t vertex, int32_t net) const {
    auto d = c.db->design;
    if (d->nets()->Get(uint32_t(net))->require_explicit_copper()) return -1;
    for (uint32_t i = 0; i < d->planes()->size(); ++i) {
      auto z = d->planes()->Get(i);
      if (int32_t(z->net()) != net)
        continue;
      if (vertex < d->pads()->size()) {
        auto p = d->pads()->Get(vertex);
        // A pour on a layer that also carries tracks may later be cut by them. Where the
        // board asks for it, a surface-mount pad lying on such a pour still gets a real via
        // instead of relying on bare contact with the pour. Through-hole pads and existing
        // vias count as before; whether the fill connects is decided by the external check.
        if (z->prefer_access_vias() && p->kind() == ir::PadType::Smd)
          continue;
        if ((p->copper_layers() & (uint32_t(1) << z->layer())) &&
            plane_at(i, c.pad(vertex)))
          return int32_t(i);
      } else {
        auto m = c.routing->copper[vertex - d->pads()->size()];
        if ((m.layers & (uint32_t(1) << z->layer())) &&
            (plane_at(i, {m.x1, m.y1}) || plane_at(i, {m.x2, m.y2})))
          return int32_t(i);
      }
    }
    return -1;
  }
  bool retained(Terminal &t) {
    const auto d = c.db->design;
    const auto raw = d->pads()->Get(t.pad);
    std::vector<uint32_t> queue{t.pad};
    ++generation;
    seen[t.pad] = generation;
    previous[t.pad] = none;
    uint32_t boundary = none;
    for (size_t at = 0; at < queue.size(); ++at) {
      auto id = queue[at];
      if (id < d->pads()->size() &&
          d->pads()->Get(id)->component() != raw->component()) {
        boundary = id;
        t.target = id;
        t.kind = "retained-terminal-tree";
        break;
      }
      auto plane = plane_vertex(id, raw->net());
      if (plane >= 0) {
        boundary = id;
        t.plane = plane;
        t.kind = "retained-plane-boundary";
        break;
      }
      for (auto next : edges[id])
        if (seen[next] != generation) {
          seen[next] = generation;
          previous[next] = id;
          queue.push_back(next);
        }
    }
    if (boundary == none)
      return false;
    for (auto id = boundary; id != none; id = previous[id])
      t.path.push_back(id);
    std::reverse(t.path.begin(), t.path.end());
    return true;
  }
};
// ---- Part 3: Work ----
// One access search over a candidate. It owns an Evaluator and lays trial copper into that
// evaluator's private state only; the candidate is not changed (realize() does that).
struct Work : RetainedPaths {
  // ---- Setup and offering a choice ----
  // offer() is the gate every generated choice passes: it must reach beyond the pad field
  // (outside), meet a required boundary if one was given, and be legal in the exact test.
  std::string source_board;
  Evaluator evaluator;
  std::vector<Terminal> terminals;
  uint64_t offered = 0, nodes = 0;
  bool complete = true, joint_complete = false, search_exhausted = false;
  bool trial_transition_banks = false;
  std::set<uint32_t> only_pads;
  std::map<uint32_t,std::vector<Goal>> required_goals;
  uint32_t trial_conflict_nodes = 0;
  bool plane_taps_first = false;
  // Scales the optional stand-off distance only, never pad or via sizes or required clearances.
  double fanout_distance_multiplier = 1;
  double fanout_extra(double extra) const {
    return extra * fanout_distance_multiplier +
           400'000 * std::max(0.0, fanout_distance_multiplier - 1.0);
  }

  uint64_t conflict_nodes = 0, conflict_reroutes = 0, conflict_solutions = 0;
  uint64_t conflict_targets = 0, conflict_timeouts = 0;
  double conflict_seconds = 0;
  std::vector<std::string> conflict_banks;
  std::vector<int32_t> selected, best;
  std::vector<std::vector<uint32_t>> joint_groups;
  struct TransitionBank {
    uint32_t component;
    std::vector<uint32_t> pads;
    uint32_t covered=0, added=0;
  };
  std::vector<TransitionBank> transition_banks;
  std::optional<pcbdc_copper> last_blocker;
  std::map<std::pair<uint32_t, uint32_t>, std::pair<pcbdc_copper, uint64_t>>
      joint_conflicts;
  size_t best_count = 0, seed_copper_count = 0;
  std::vector<uint32_t> copper_owner;
  uint64_t compatibility_queries = 0, compatibility_tests = 0;
  uint64_t compiled_options = 0, compiled_words = 0, domain_updates = 0;
  uint64_t conflict_backjumps = 0;
  std::vector<pcbdc_copper> feedback;
  std::vector<std::vector<size_t>> feedback_nets;
  std::unique_ptr<CopperGrid> feedback_index;
  std::vector<uint32_t> feedback_seen;
  uint32_t feedback_generation = 0;
  std::string feedback_key;
  Work(const Candidate &input, double seconds, const std::string &board = {})
      : RetainedPaths(input),
        source_board(board.empty() && input.repair_contract
                         ? input.repair_contract->board_sha256
                         : board),
        evaluator(input,
                  {100'000'000, 1'000'000'000, seconds, 50'000, 0, 2'000'000, 0, 0, 0, 0, 0, 0},
                  0) {
    evaluator.state->copper = input.routing->copper;
    evaluator.state->index = input.routing->index;
    evaluator.explain_rejection = true;
    seed_copper_count = input.routing->copper.size();
    copper_owner.resize(seed_copper_count, none);
    if (input.global_plan) {
      feedback_key = global_identity(input);
      feedback_nets.resize(input.db->design->nets()->size());
      feedback_index = std::make_unique<CopperGrid>(*input.db);
      for (const auto &g : routing_guides(input)) {
        const auto id = uint32_t(feedback.size());
        auto rules = input.db->design->rules();
        pcbdc_copper m{g.x1, g.y1, g.x2, g.y2,
                    g.via ? rules->via_diameter_nm()
                          : input.db->design->nets()->Get(g.net)->width_nm(),
                    g.via ? rules->via_drill_nm() : 0,
                    int32_t(g.net),
                    g.via ? evaluator.full_layers : uint32_t(1) << g.layer};
        feedback.push_back(m);
        feedback_nets[g.net].push_back(id);
        feedback_index->insert(m, id);
      }
      feedback_seen.resize(feedback.size());
    }
  }
  void price_guides(Choice &choice) {
    if (!feedback_index)
      return;
    std::set<int32_t> competing;
    for (auto m : choice.copper) {
      if (++feedback_generation == 0) {
        std::fill(feedback_seen.begin(), feedback_seen.end(), 0);
        ++feedback_generation;
      }
      const auto area = package::bounds(m, evaluator.max_clearance + 2);
      feedback_index->cells(area, m.layers, [&](size_t cell) {
        const auto &page = feedback_index->pages[cell / 64];
        if (!page || !page->cells[cell % 64])
          return;
        for (auto id : *page->cells[cell % 64]) {
          if (feedback_seen[id] == feedback_generation)
            continue;
          feedback_seen[id] = feedback_generation;
          if (feedback[id].net != m.net &&
              copper_conflict(*c.db, m, feedback[id]))
            competing.insert(feedback[id].net);
        }
      });
    }
    choice.guide_conflicts = uint32_t(competing.size());
    if (choice.plane < 0) {
      const auto end = geo::Point{geo::Real(choice.channel.x2),
                                 geo::Real(choice.channel.y2)};
      auto distance = std::numeric_limits<geo::Real>::infinity();
      for (auto id : feedback_nets[uint32_t(choice.channel.net)]) {
        const auto &m = feedback[id];
        if (m.layers & choice.channel.layers)
          distance = std::min(distance, geo::segment_distance(
              end, end, {geo::Real(m.x1), geo::Real(m.y1)},
              {geo::Real(m.x2), geo::Real(m.y2)}));
      }
      if (std::isfinite(distance))
        choice.guide_distance_nm = std::sqrt(double(distance));
    }
    // These prices only order the choices. They never make a choice illegal and never
    // remove one; all choices and their raw measurements are kept for the report.
    choice.cost += double(choice.guide_conflicts) * 5'000'000 +
                   choice.guide_distance_nm * 2;
  }
  bool commit(const Choice &choice, int32_t net, bool retain = false,
              uint32_t owner = none) {
    auto &e = evaluator;
    const auto count = e.state->copper.size();
    auto index = e.state->index;
    auto rollback = [&] {
      e.state->copper.resize(count);
      e.state->index = index;
    };
    try {
      for (auto m : choice.copper) {
        require(m.net == net, "Mixed-net access choice");
        if (!e.clear({m.x1, m.y1}, {m.x2, m.y2}, m.layers, m.width_nm, net,
                     m.drill_nm)) {
          last_blocker.reset();
          if (e.rejection_kind &&
              std::strcmp(e.rejection_kind, "copper") == 0 &&
              e.rejection_object < e.state->copper.size())
            last_blocker = e.state->copper[e.rejection_object];
          rollback();
          return false;
        }
        e.state->index.insert(m, uint32_t(e.state->copper.size()));
        if (copper_owner.size() <= e.state->copper.size())
          copper_owner.resize(e.state->copper.size() + 1, none);
        copper_owner[e.state->copper.size()] = owner;
        e.state->copper.push_back(m);
      }
      if (!retain)
        rollback();
      return true;
    } catch (...) {
      rollback();
      throw;
    }
  }
  Choice make(uint32_t pad, const std::string &name,
              const std::vector<Goal> &path, int32_t plane = -1) const {
    Choice choice;
    choice.pattern = name;
    choice.plane = plane;
    auto d = c.db->design;
    auto net = d->pads()->Get(pad)->net();
    auto r = d->rules();
    for (size_t i = 1; i < path.size(); ++i) {
      auto a = path[i - 1], b = path[i];
      bool via = a.layer != b.layer;
      if (!via && a.point.x == b.point.x && a.point.y == b.point.y)
        continue;
      require(!via || (a.point.x == b.point.x && a.point.y == b.point.y),
              "Invalid access transition");
      pcbdc_copper m{a.point.x,
                  a.point.y,
                  b.point.x,
                  b.point.y,
                  via ? r->via_diameter_nm()
                      : d->nets()->Get(uint32_t(net))->width_nm(),
                  via ? r->via_drill_nm() : 0,
                  net,
                  via ? evaluator.full_layers : uint32_t(1) << a.layer};
      choice.copper.push_back(m);
      choice.cost += via ? 2'000'000
                         : std::hypot(double(m.x2 - m.x1), double(m.y2 - m.y1));
    }
    require(!choice.copper.empty() &&
                (!choice.copper.back().drill_nm || plane >= 0),
            "Missing physical channel witness");
    if (plane < 0)
      choice.channel = choice.copper.back();
    return choice;
  }
  bool outside(uint32_t id, const pcbdc_copper &channel) const {
    auto raw = c.db->design->pads()->Get(id);
    auto n = c.db->design->nets()->Get(uint32_t(raw->net()));
    auto page = c.spatial(raw->component() / page_size);
    const auto &pad = page->prepared[id - page->first_pad];
    auto local = [&](int64_t x, int64_t y) {
      auto dx = x - pad.x, dy = y - pad.y;
      return geo::Point{pad.cs * dx - pad.sn * dy, pad.sn * dx + pad.cs * dy};
    };
    return geo::segment_rectangle(local(channel.x1, channel.y1),
                                  local(channel.x2, channel.y2),
                                  pad.hx - pad.corner, pad.hy - pad.corner) >=
           geo::square(pad.corner + geo::Real(channel.width_nm) / 2 +
                       n->clearance_nm());
  }
  bool meets_boundary(uint32_t pad,const Choice &choice) const {
    const auto found=required_goals.find(pad);
    if(found==required_goals.end())return true;
    for(auto goal:found->second) {
      pcbdc_copper point{goal.point.x,goal.point.y,goal.point.x,goal.point.y,0,0,
                      c.db->design->pads()->Get(pad)->net(),uint32_t(1)<<goal.layer};
      if(std::none_of(choice.copper.begin(),choice.copper.end(),
                      [&](auto m){return copper_contact(m,point);}))return false;
    }
    return true;
  }
  void offer(Terminal &t, Choice choice) {
    ++offered;
    if(!meets_boundary(t.pad,choice)) {
      t.failures.push_back({std::move(choice),"required-boundary-missing",t.pad});return;
    }
    if (choice.plane < 0 && !outside(t.pad, choice.channel)) {
      t.failures.push_back({std::move(choice), "terminal-envelope", t.pad});
      return;
    }
    if (choice.plane >= 0) {
      require(uint32_t(choice.plane) < c.db->design->planes()->size(),
              "Unknown access plane");
      auto plane = c.db->design->planes()->Get(uint32_t(choice.plane));
      const auto &last = choice.copper.back();
      require(last.drill_nm && last.net == int32_t(plane->net()) &&
                  (last.layers & (uint32_t(1) << plane->layer())) &&
                  plane_at(uint32_t(choice.plane), {last.x1, last.y1}),
              "Plane tap lacks an exact declared-region boundary");
    }
    if (commit(choice, c.db->design->pads()->Get(t.pad)->net())) {
      price_guides(choice);
      t.choices.push_back(std::move(choice));
    } else
      t.failures.push_back(
          {std::move(choice),
           evaluator.rejection_kind ? evaluator.rejection_kind : "unknown",
           evaluator.rejection_object});
  }
  // ---- Generating choices ----
  // declared_fanout() builds the pattern a board declares for a package; generate() builds
  // the generic choices for one pad (rays out of the pad field on its own layers, with and
  // without a via, and plane taps); local_refine() searches locally when those do not suffice.
  //
  // Board-declared fanout (schema Fanout): the pin escapes along the outward
  // axis of its package side to a via on ring (rank along the side mod rings).
  // Ring 0 clears the whole package pad field; rings are ring_pitch_nm apart.
  // Plane-net pins tap their plane at the site. Exact legality comes from
  // offer(); compatibility between pins from the access selector.
  template <class Index, class Pad>
  void declared_fanout(Terminal &t, const ir::Pad *raw, const ir::Net *n,
                       pcbdc_point origin, const Index &index, const Pad &pad,
                       uint32_t allowed, int64_t channel_length) {
    const auto d = c.db->design;
    auto component = d->components()->Get(raw->component());
    const auto spec = component->fanout();
    if (!spec || spec->rings() == 0)
      return;
    const auto centre = c.pose(raw->component());
    const double vx = double(origin.x - centre.x), vy = double(origin.y - centre.y);
    if (std::abs(vx) < 1 && std::abs(vy) < 1)
      return; // centre (exposed) pad: plane taps handle it
    bool horizontal = std::abs(vx) >= std::abs(vy);
    double dx = horizontal ? (vx > 0 ? 1 : -1) : 0,
           dy = horizontal ? 0 : (vy > 0 ? 1 : -1);
    // Single-row connector (all lands on one line through the component origin):
    // there is no package side to leave from. Escape perpendicular to the row,
    // alternating sides along it, rings staggered among same-side lands.
    bool row = false;
    uint32_t row_rank = 0;
    for (int axis = 0; axis < 2 && !row; ++axis) {
      const double across = axis ? vx : vy;
      if (std::abs(across) >= 300'000)
        continue;
      uint32_t count = 0, lower = 0;
      for (uint32_t p = component->first_pad();
           p < component->first_pad() + component->pad_count(); ++p) {
        const auto &other = index->prepared[p - index->first_pad];
        const double ox = double(other.x - centre.x), oy = double(other.y - centre.y);
        if (std::abs((axis ? ox : oy) - across) > 1000)
          continue;
        ++count;
        lower += (axis ? oy < vy : ox < vx);
      }
      if (count >= 4) {
        row = true;
        row_rank = lower;
        const double sign = lower % 2 ? 1 : -1;
        horizontal = axis != 0;
        dx = axis ? sign : 0;
        dy = axis ? 0 : sign;
      }
    }
    // Rank along the side among pins sharing this outward axis.
    uint32_t rank = 0, side_pins = 0;
    double outer = 0, side_low = 1e18, side_high = -1e18;
    const auto own_tangent = -double(origin.x) * dy + double(origin.y) * dx;
    for (uint32_t p = component->first_pad();
         p < component->first_pad() + component->pad_count(); ++p) {
      const auto &other = index->prepared[p - index->first_pad];
      const double ox = double(other.x - centre.x), oy = double(other.y - centre.y);
      const double normal = double(other.x - origin.x) * dx + double(other.y - origin.y) * dy;
      const auto lx = other.cs * dx - other.sn * dy, ly = other.sn * dx + other.cs * dy;
      if (row && std::abs(normal) > 1000)
        continue; // off-row lands (mounting tabs) do not set the ring distance
      outer = std::max(outer, normal + double(std::abs(lx) * other.hx + std::abs(ly) * other.hy));
      const bool same_side = horizontal ? std::abs(ox) >= std::abs(oy) && (ox > 0) == (dx > 0)
                                        : std::abs(oy) > std::abs(ox) && (oy > 0) == (dy > 0);
      // The exposed centre pad belongs to no side.
      const bool off_centre = std::max(std::abs(ox), std::abs(oy)) > 500'000;
      side_pins += same_side && off_centre;
      if (same_side && off_centre) {
        const auto tangent = -double(other.x) * dy + double(other.y) * dx;
        side_low = std::min(side_low, tangent);
        side_high = std::max(side_high, tangent);
      }
      if (same_side && off_centre && p != t.pad &&
          -double(other.x) * dy + double(other.y) * dx < own_tangent)
        ++rank;
    }
    if (row) {
      rank = row_rank / 2;
      side_pins = 1; // no fan along a row: lands keep their own column
    }
    const auto ring = rank % spec->rings();
    const auto clearance = std::max(n->clearance_nm(), d->rules()->clearance_nm());
    // A fanned side spreads from the pin pitch to fan_pitch before its first
    // ring: the end pins shift most, and 1.3x that shift of radial run keeps
    // neighbouring diagonals a clearance apart. Outer-ring tracks then pass
    // ring 0 radially, midway between its vias (knee).
    const auto stub = std::llround(outer + double(n->width_nm()) / 2 + double(clearance) + 50'000);
    const double max_shift = spec->fan_pitch_nm() > 0 && side_pins > 1
        ? std::max(0.0, ((double(side_pins) - 1) * double(spec->fan_pitch_nm()) - (side_high - side_low)) / 2)
        : 0;
    const double ring0 = std::max(outer + double(d->rules()->via_diameter_nm()) / 2 + double(clearance) + 50'000,
                                  double(stub) + 1.3 * max_shift);
    const auto distance = std::llround(ring0 + fanout_extra(double(ring) * double(spec->ring_pitch_nm())));
    // Fan: the via moves along the side so that vias are fan_pitch apart; the
    // pin first clears the pad field (stub), then runs diagonally to the via.
    const double side_centre = -double(centre.x) * dy + double(centre.y) * dx;
    const double shift = spec->fan_pitch_nm() > 0
        ? side_centre + (double(rank) - (double(side_pins) - 1) / 2) *
                            double(spec->fan_pitch_nm()) - own_tangent
        : 0;
    const pcbdc_point knee{std::llround(origin.x + dx * ring0 - dy * shift),
                        std::llround(origin.y + dy * ring0 + dx * shift)};
    const pcbdc_point exit{std::llround(origin.x + dx * stub), std::llround(origin.y + dy * stub)};
    const pcbdc_point site{std::llround(origin.x + dx * distance - dy * shift),
                        std::llround(origin.y + dy * distance + dx * shift)},
        tail{std::llround(origin.x + dx * (distance + channel_length) - dy * shift),
             std::llround(origin.y + dy * (distance + channel_length) + dx * shift)};
    const bool fanned = spec->fan_pitch_nm() > 0 && std::llabs(std::llround(shift)) > 1000;
    (void)pad;
    for (uint32_t from = 0; from < d->layers()->size(); ++from) {
      if (!(raw->copper_layers() & allowed & (uint32_t(1) << from)))
        continue;
      for (uint32_t z = 0; z < d->planes()->size(); ++z) {
        auto plane = d->planes()->Get(z);
        if (!n->require_explicit_copper() && int32_t(plane->net()) == raw->net() && plane->layer() != from &&
            plane_at(z, site)) {
          auto choice = fanned
              ? make(t.pad, "declared-fanout-plane-tap",
                     ring ? std::vector<RoutePoint>{{origin, from}, {exit, from}, {knee, from}, {site, from}, {site, plane->layer()}}
                          : std::vector<RoutePoint>{{origin, from}, {exit, from}, {site, from}, {site, plane->layer()}}, int32_t(z))
              : make(t.pad, "declared-fanout-plane-tap",
                     {{origin, from}, {site, from}, {site, plane->layer()}}, int32_t(z));
          choice.cost = 1 + ring;
          offer(t, std::move(choice));
        }
      }
      for (uint32_t to = 0; to < d->layers()->size(); ++to)
        if (to != from && (allowed & (uint32_t(1) << to))) {
          auto choice = fanned
              ? make(t.pad, "declared-fanout",
                     ring ? std::vector<RoutePoint>{{origin, from}, {exit, from}, {knee, from}, {site, from}, {site, to}, {tail, to}}
                          : std::vector<RoutePoint>{{origin, from}, {exit, from}, {site, from}, {site, to}, {tail, to}})
              : make(t.pad, "declared-fanout",
                     {{origin, from}, {site, from}, {site, to}, {tail, to}});
          choice.cost = 1 + ring;
          offer(t, std::move(choice));
        }
    }
  }
  void generate(Terminal &t) {
    const auto d = c.db->design;
    auto raw = d->pads()->Get(t.pad);
    auto n = d->nets()->Get(uint32_t(raw->net()));
    const auto origin = c.pad(t.pad);
    auto index = c.spatial(raw->component() / page_size);
    const auto &pad = index->prepared[t.pad - index->first_pad];
    auto allowed = n->allowed_layers() & evaluator.signal_layers;
    std::vector<Choice> field_choices;
    const int64_t channel_length =
        std::max<int64_t>(std::llround(600'000 * fanout_distance_multiplier),
                          2 * (n->width_nm() + n->clearance_nm()));
    // A board-declared fanout is preferred: generic patterns stay available, but with a
    // heavy penalty, so the selection takes them only for pins whose fanout conflicts with
    // neighbours. Without the penalty the declared fanout is often not chosen; making it
    // the only choice leaves some pins with no escape at all.
    const auto declared_from = t.choices.size();
    declared_fanout(t, raw, n, origin, index, pad, allowed, channel_length);
    const auto generic_from = t.choices.size();
    const bool declared = generic_from > declared_from;
    std::vector<std::pair<double, double>> directions;
    for (int i = 0; i < 8; ++i) {
      auto theta = std::numbers::pi * i / 4;
      directions.push_back({std::cos(theta), std::sin(theta)});
    }
    // Rays also follow the pad's own rotated axes: board axes alone miss rows of narrow rotated pads.
    directions.push_back({double(pad.cs), double(-pad.sn)});
    directions.push_back({double(-pad.cs), double(pad.sn)});
    directions.push_back({double(pad.sn), double(pad.cs)});
    directions.push_back({double(-pad.sn), double(-pad.cs)});
    for (uint32_t from = 0; from < d->layers()->size(); ++from)
      if (raw->copper_layers() & allowed & (uint32_t(1) << from))
        for (auto [dx, dy] : directions) {
          const auto local_x = pad.cs * dx - pad.sn * dy,
                     local_y = pad.sn * dx + pad.cs * dy;
          const auto extent =
              std::abs(local_x) * pad.hx + std::abs(local_y) * pad.hy;
          const auto radius =
              extent + n->width_nm() / 2 + n->clearance_nm() + 50'000;
          const auto via_radius = extent + d->rules()->via_diameter_nm() / 2 +
                                  d->rules()->same_net_pad_clearance_nm() +
                                  50'000;
          auto point = [&](double distance, double tangent = 0) {
            return pcbdc_point{
                std::llround(origin.x + dx * distance - dy * tangent),
                std::llround(origin.y + dy * distance + dx * tangent)};
          };
          // A via must clear the surrounding package's pad field, not just its
          // own source pad. Project the actual transformed pads onto the ray;
          // final exact checks include all other components and every layer.
          auto package_radius = via_radius;
          auto component = d->components()->Get(raw->component());
          const auto via_half = d->rules()->via_diameter_nm() / 2;
          for (uint32_t p = component->first_pad();
               p < component->first_pad() + component->pad_count(); ++p) {
            const auto &other = index->prepared[p - index->first_pad];
            const auto px = other.x - origin.x, py = other.y - origin.y;
            const auto normal = px * dx + py * dy;
            const auto tangent = -px * dy + py * dx;
            const auto ox = other.cs * dx - other.sn * dy,
                       oy = other.sn * dx + other.cs * dy;
            const auto half_normal = std::abs(ox) * other.hx +
                                     std::abs(oy) * other.hy;
            const auto half_tangent = std::abs(oy) * other.hx +
                                      std::abs(ox) * other.hy;
            const auto clearance =
                other.net == raw->net() && other.smd
                    ? d->rules()->same_net_pad_clearance_nm()
                    : std::max(n->clearance_nm(), other.net >= 0
                                      ? d->nets()->Get(uint32_t(other.net))->clearance_nm()
                                      : d->rules()->clearance_nm());
            if (std::abs(tangent) <= half_tangent + via_half + clearance + 50'000)
              package_radius = std::max(package_radius, normal + half_normal +
                                          via_half + clearance + 50'000);
          }
          std::set<int64_t> via_sites;
          for (int64_t unscaled_extra : {0, 400'000, 800'000}) {
            const auto extra = std::llround(fanout_extra(double(unscaled_extra)));
            via_sites.insert(std::llround(via_radius + extra));
            if (package_radius > via_radius + 2) {
              const auto distance = std::llround(package_radius + extra);
              via_sites.insert(distance);
              const auto site = point(double(distance));
              const auto tail = point(double(distance + channel_length));
              for (uint32_t to = 0; to < d->layers()->size(); ++to)
                if (to != from && (allowed & (uint32_t(1) << to)))
                  field_choices.push_back(make(t.pad, "package-field-via",
                      {{origin, from}, {site, from}, {site, to}, {tail, to}}));
            }
          }
          for (auto distance : via_sites) {
            const auto site = point(double(distance));
            for (uint32_t z = 0; z < d->planes()->size(); ++z) {
              auto plane = d->planes()->Get(z);
              if (!n->require_explicit_copper() && int32_t(plane->net()) == raw->net() &&
                  plane->layer() != from && plane_at(z, site))
                field_choices.push_back(make(t.pad, "package-plane-tap",
                    {{origin, from}, {site, from}, {site, plane->layer()}},
                    int32_t(z)));
            }
          }
          for (int64_t unscaled_extra : {0, 400'000, 800'000}) {
            const auto extra = std::llround(fanout_extra(double(unscaled_extra)));
            auto end = point(double(radius + extra)),
                 tail = point(double(radius + extra + channel_length));
            offer(t, make(t.pad, "straight",
                          {{origin, from}, {end, from}, {tail, from}}));
            for (int sign : {-1, 1}) {
              auto turn =
                  point(double(radius + extra), double(sign * channel_length));
              offer(t, make(t.pad, "normal-tangential-dogleg",
                            {{origin, from}, {end, from}, {turn, from}}));
            }
            for (int64_t shift : {-300'000, -100'000, 100'000, 300'000}) {
              auto bend = point(0, double(shift)),
                   exit = point(double(radius + extra), double(shift)),
                   next = point(double(radius + extra + channel_length),
                                double(shift));
              offer(t, make(t.pad, "tangential-dogleg",
                            {{origin, from},
                             {bend, from},
                             {exit, from},
                             {next, from}}));
            }
            auto site = point(double(via_radius + extra)),
                 next = point(double(via_radius + extra + channel_length));
            for (uint32_t to = 0; to < d->layers()->size(); ++to)
              if (to != from && (allowed & (uint32_t(1) << to)))
                offer(t, make(t.pad, "staggered-via",
                              {{origin, from},
                               {site, from},
                               {site, to},
                               {next, to}}));
          }
        }
    // Crowded pad rows need end points exactly at clearance distance from their neighbours.
    // Each shared first segment is tested once; if it is refused, so is everything that starts with it.
    if (t.choices.size() <= 4) {
      for (uint32_t from = 0; from < d->layers()->size(); ++from)
        if (raw->copper_layers() & allowed & (uint32_t(1) << from))
          for (auto [dx, dy] : std::array<std::pair<double, double>, 4>{
                   {{double(pad.cs), double(-pad.sn)},
                    {double(-pad.cs), double(pad.sn)},
                    {double(pad.sn), double(pad.cs)},
                    {double(-pad.sn), double(-pad.cs)}}}) {
            const auto local_x = pad.cs * dx - pad.sn * dy,
                       local_y = pad.sn * dx + pad.cs * dy;
            const double edge = double(std::abs(local_x) * pad.hx +
                                       std::abs(local_y) * pad.hy) +
                                double(n->width_nm()) / 2 + n->clearance_nm() +
                                2;
            auto point = [&](double normal, double tangent) {
              return pcbdc_point{
                  std::llround(origin.x + dx * normal - dy * tangent),
                  std::llround(origin.y + dy * normal + dx * tangent)};
            };
            const auto tangent_extent =
                std::abs(local_y) * pad.hx + std::abs(local_x) * pad.hy;
            std::set<int64_t> shifts{-125'000, -100'000, -75'000, -50'000,
                                     -25'000,  0,        25'000,  50'000,
                                     75'000,   100'000,  125'000};
            // Include the physical corner of rotated and elongated pads. A
            // fixed 0.125 mm offset does not reach their legal exit corridors.
            for (auto distance :
                 {tangent_extent / 2, tangent_extent,
                  tangent_extent + geo::Real(n->width_nm()) / 2}) {
              shifts.insert(std::llround(distance));
              shifts.insert(-std::llround(distance));
            }
            for (int64_t extra : {0, 25'000, 50'000, 75'000, 100'000, 150'000,
                                  200'000, 300'000, 400'000, 600'000, 800'000})
              for (int64_t shift : shifts) {
                auto bend = point(0, double(shift)),
                     end = point(edge + extra, double(shift));
                auto prefix = make(t.pad, "refinement-blocked-prefix",
                                   {{origin, from}, {bend, from}, {end, from}});
                ++offered;
                if (!commit(prefix, raw->net())) {
                  t.failures.push_back({std::move(prefix),
                                        evaluator.rejection_kind
                                            ? evaluator.rejection_kind
                                            : "unknown",
                                        evaluator.rejection_object});
                  continue;
                }
                for (int direction : {0, -1, 1}) {
                  auto tail =
                      direction == 0
                          ? point(edge + extra + channel_length, double(shift))
                          : point(edge + extra,
                                  double(shift + direction * channel_length));
                  offer(t, make(t.pad, "clearance-boundary-dogleg",
                                {{origin, from},
                                 {bend, from},
                                 {end, from},
                                 {tail, from}}));
                  for (uint32_t to = 0; to < d->layers()->size(); ++to)
                    if (to != from && (allowed & (uint32_t(1) << to)))
                      offer(t, make(t.pad, "clearance-boundary-via",
                                    {{origin, from},
                                     {bend, from},
                                     {end, from},
                                     {end, to},
                                     {tail, to}}));
                }
              }
          }
    }
    // The choices generated above are kept: the additional ones below are added to them
    // and never replace a legal choice.
    for (auto &choice : field_choices)
      offer(t, std::move(choice));
    if (declared)
      for (size_t k = generic_from; k < t.choices.size(); ++k)
        t.choices[k].cost += 1e12;
    finalize(t);
  }
  static void finalize(Terminal &t) {
    std::stable_sort(
        t.choices.begin(), t.choices.end(),
        [](const auto &a, const auto &b) { return a.cost < b.cost; });
    std::set<std::vector<CopperKey>> unique;
    std::erase_if(t.choices, [&](const auto &choice) {
      std::vector<CopperKey> keys;
      for (auto m : choice.copper)
        keys.push_back(copper_key(m));
      return !unique.insert(keys).second;
    });
  }
  void local_refine(Terminal &t, bool transitions_only = false) {
    auto &e = evaluator;
    const auto d = c.db->design;
    auto raw = d->pads()->Get(t.pad);
    auto n = d->nets()->Get(uint32_t(raw->net()));
    auto allowed = n->allowed_layers() & e.signal_layers;
    auto source = c.pad(t.pad);
    const int64_t radius = 3'000'000;
    Bounds window{source.x - radius, source.y - radius, source.x + radius,
                  source.y + radius};
    using Key = std::tuple<int64_t, int64_t, uint32_t>;
    std::map<Key, std::vector<pcbdc_copper>> channels;
    std::set<CopperKey> unique;
    auto consider = [&](const Choice &choice) {
      auto m = choice.channel;
      if (m.drill_nm || !m.layers || std::popcount(m.layers) != 1 ||
          std::hypot(double(m.x2 - m.x1), double(m.y2 - m.y1)) < 599'998 ||
          !package::inside(window, {m.x1, m.y1}) || !outside(t.pad, m) ||
          !unique.insert(copper_key(m)).second)
        return;
      Choice tail;
      tail.copper.push_back(m);
      if (!commit(tail, raw->net()))
        return;
      channels[{m.x1, m.y1, std::countr_zero(m.layers)}].push_back(m);
    };
    for (const auto &choice : t.choices)
      consider(choice);
    for (const auto &failure : t.failures)
      consider(failure.choice);
    t.local_targets = uint32_t(channels.size());
    t.local_status = "no-legal-channel-target-in-window";
    if (channels.empty())
      return;
    e.accesses.resize(d->pads()->size());
    auto count = e.state->copper.size();
    auto index = e.state->index;
    const auto original_grid = e.options.grid_nm;
    const auto initial = t.choices.size();
    const auto expansions = e.state->expansions;
    try {
      for (int64_t grid : {50'000, 25'000}) {
        e.options.grid_nm = grid;
        t.local_grid_nm = grid;
        for (uint32_t layer = 0; layer < d->layers()->size(); ++layer)
          if ((allowed & (uint32_t(1) << layer)) &&
              (!transitions_only || !(raw->copper_layers() & (uint32_t(1) << layer)))) {
            std::vector<Goal> targets;
            for (const auto &[key, tails] : channels) {
              (void)tails;
              if (std::get<2>(key) == layer)
                targets.push_back(
                    {{std::get<0>(key), std::get<1>(key)}, layer});
            }
            if (targets.empty())
              continue;
            Goal reached{};
            if (e.maze(source, raw->copper_layers() & allowed, targets, allowed,
                       raw->net(), t.pad, -1, UINT64_MAX, &window, &reached)) {
              auto path = std::vector<pcbdc_copper>(
                  e.state->copper.begin() + count, e.state->copper.end());
              for (auto channel : channels.at(
                       {reached.point.x, reached.point.y, reached.layer})) {
                Choice choice;
                choice.pattern =
                    "local-package-refinement/" + std::to_string(grid);
                choice.copper = path;
                choice.copper.push_back(channel);
                choice.channel = channel;
                for (auto m : choice.copper)
                  choice.cost += m.drill_nm ? 2'000'000
                                            : std::hypot(double(m.x2 - m.x1),
                                                         double(m.y2 - m.y1));
                e.state->copper.resize(count);
                e.state->index = index;
                auto before = t.choices.size();
                offer(t, std::move(choice));
                if (t.choices.size() > before)
                  break;
              }
            }
            e.state->copper.resize(count);
            e.state->index = index;
          }
        if (t.choices.size() > initial)
          break;
      }
    } catch (...) {
      e.state->copper.resize(count);
      e.state->index = index;
      e.options.grid_nm = original_grid;
      throw;
    }
    e.options.grid_nm = original_grid;
    t.local_expansions = e.state->expansions - expansions;
    t.local_status = t.choices.size() > initial
                         ? "exact-alternatives-found"
                         : "no-path-found-in-local-window";
  }
  // ---- Selecting one choice per pad ----
  // Every offered choice is legal on its own. What can still rule it out is the copper of
  // choices selected for other pads, so compatible() tests a choice against that copper only,
  // and every commit tests it against everything again. greedy_seed() and solve() search for
  // an assignment; select_compiled() does the same on precomputed conflicts between choices.
  bool compatible(const Choice &choice, uint32_t pad) {
    auto &e = evaluator;
    ++compatibility_queries;
    ++e.state->predicates;
    e.budget();
    for (auto m : choice.copper) {
      if (e.seen.size() < e.state->copper.size())
        e.seen.resize(e.state->copper.size());
      if (++e.seen_generation == 0) {
        std::fill(e.seen.begin(), e.seen.end(), 0);
        ++e.seen_generation;
      }
      const auto rules = c.db->design->rules();
      const auto halo = m.width_nm / 2 +
                        std::max({e.max_clearance, rules->hole_clearance_nm(),
                                  rules->pad_hole_clearance_nm()}) +
                        2;
      Bounds area{std::min(m.x1, m.x2) - halo, std::min(m.y1, m.y2) - halo,
                  std::max(m.x1, m.x2) + halo, std::max(m.y1, m.y2) + halo};
      bool clear = true;
      e.state->index.cells(area, m.layers, [&](size_t cell) {
        if (!clear)
          return;
        const auto &page = e.state->index.pages[cell / 64];
        if (!page || !page->cells[cell % 64])
          return;
        for (auto i : *page->cells[cell % 64]) {
          if (i < seed_copper_count || e.seen[i] == e.seen_generation)
            continue;
          e.seen[i] = e.seen_generation;
          ++compatibility_tests;
          ++e.state->copper_tests;
          if (copper_conflict(*c.db, m, e.state->copper[i])) {
            last_blocker = e.state->copper[i];
            clear = false;
            if (i < copper_owner.size() && copper_owner[i] != none &&
                copper_owner[i] != pad) {
              auto pair = std::minmax(pad, copper_owner[i]);
              auto &hit = joint_conflicts[{pair.first, pair.second}];
              hit.first = e.state->copper[i];
              ++hit.second;
            }
            break;
          }
        }
      });
      if (!clear)
        return false;
    }
    return true;
  }
  std::pair<size_t, std::vector<size_t>>
  next_domain(const std::vector<size_t> &ids, size_t at) {
    size_t position = at, limit = SIZE_MAX;
    std::vector<size_t> best_domain;
    for (size_t j = at; j < ids.size(); ++j) {
      const auto &t = terminals[ids[j]];
      std::vector<size_t> domain;
      for (size_t i = 0; i < t.choices.size(); ++i) {
        if (compatible(t.choices[i], t.pad))
          domain.push_back(i);
        if (domain.size() >= limit)
          break;
      }
      if (domain.size() < limit) {
        position = j;
        limit = domain.size();
        best_domain = std::move(domain);
      }
      if (!limit)
        break;
    }
    return {position, std::move(best_domain)};
  }
  void greedy_seed(const std::vector<size_t> &ids) {
    auto order = ids;
    const auto before = selected;
    const auto count = evaluator.state->copper.size();
    const auto index = evaluator.state->index;
    size_t assigned = 0;
    for (size_t at = 0; at < order.size(); ++at) {
      evaluator.budget();
      if (++nodes > 50'000) {
        search_exhausted = true;
        break;
      }
      auto [position, domain] = next_domain(order, at);
      std::swap(order[at], order[position]);
      if (domain.empty())
        continue;
      const auto id = order[at];
      auto &t = terminals[id];
      require(commit(t.choices[domain.front()],
                     c.db->design->pads()->Get(t.pad)->net(), true, t.pad),
              "Joint compatibility delta disagrees with exact geometry");
      selected[id] = int32_t(domain.front());
      ++assigned;
      if (assigned > best_count) {
        best_count = assigned;
        best = selected;
      }
    }
    evaluator.state->copper.resize(count);
    evaluator.state->index = index;
    selected = before;
  }
  bool solve(const std::vector<size_t> &ids, size_t at, size_t assigned,
             bool allow_skip = true) {
    evaluator.budget();
    if (++nodes > 50'000) {
      search_exhausted = true;
      return false;
    }
    if (assigned > best_count) {
      best_count = assigned;
      best = selected;
    }
    if (at == ids.size())
      return assigned == ids.size();
    if (assigned + ids.size() - at <= best_count)
      return false;
    auto order = ids;
    auto [position, domain] = next_domain(order, at);
    std::swap(order[at], order[position]);
    const auto id = order[at];
    auto &t = terminals[id];
    // A pad with no choice left means the choices made so far cannot be completed:
    // backtrack now instead of trying the pads that come later.
    for (auto i : domain) {
      const auto count = evaluator.state->copper.size();
      const auto index = evaluator.state->index;
      require(commit(t.choices[i], c.db->design->pads()->Get(t.pad)->net(),
                     true, t.pad),
              "Joint compatibility delta disagrees with exact geometry");
      selected[id] = int32_t(i);
      if (solve(order, at + 1, assigned + 1, allow_skip))
        return true;
      selected[id] = -1;
      evaluator.state->copper.resize(count);
      evaluator.state->index = index;
      if (search_exhausted)
        return false;
    }
    return allow_skip && solve(order, at + 1, assigned, allow_skip);
  }
  // The exact conflicts between choices are computed once. The search then works on sets
  // of remaining choices per pad (bit masks with an undo trail), not on copper. The result
  // is laid and tested again as real copper before it is accepted. A choice may be a single
  // pad's escape or a pattern for a whole row of pads.
  void select_compiled(const std::vector<size_t> &ids) {
    struct Mask {
      size_t terminal;
      std::vector<uint64_t> words;
    };
    struct Cached {
      bool ready = false;
      std::vector<Mask> masks;
    };
    struct Edit {
      size_t terminal, word, cause;
      uint64_t old;
    };
    const size_t count = ids.size();
    std::vector<std::vector<uint64_t>> domains(count);
    std::vector<std::vector<Cached>> cached(count);
    std::vector<std::vector<Bounds>> bounds(count);
    std::vector<Bounds> envelopes(count);
    std::vector<std::vector<size_t>> neighbors(count);
    std::vector<bool> assigned(count, false);
    std::vector<Edit> trail;
    const auto rules = c.db->design->rules();
    int64_t gap = std::max({evaluator.max_clearance, rules->hole_clearance_nm(),
                            rules->pad_hole_clearance_nm()});
    for (size_t a = 0; a < count; ++a) {
      const auto &choices = terminals[ids[a]].choices;
      cached[a].resize(choices.size());
      bounds[a].resize(choices.size());
      domains[a].assign((choices.size() + 63) / 64, UINT64_MAX);
      if (choices.size() % 64)
        domains[a].back() = (uint64_t(1) << (choices.size() % 64)) - 1;
      for (size_t k = 0; k < choices.size(); ++k) {
        for (auto m : choices[k].copper)
          bounds[a][k].merge(package::bounds(m, gap + 2));
        envelopes[a].merge(bounds[a][k]);
      }
    }
    for (size_t a = 0; a < count; ++a)
      for (size_t b = 0; b < a; ++b)
        if (envelopes[a].meets(envelopes[b])) {
          neighbors[a].push_back(b);
          neighbors[b].push_back(a);
        }
    auto undo = [&](size_t size) {
      while (trail.size() > size) {
        auto v = trail.back();
        trail.pop_back();
        domains[v.terminal][v.word] = v.old;
      }
    };
    auto propagate = [&](size_t a, size_t option) {
      auto &entry = cached[a][option];
      if (!entry.ready) {
        ++compiled_options;
        const auto &choice = terminals[ids[a]].choices[option];
        for (auto b : neighbors[a]) {
          Mask mask{b, std::vector<uint64_t>(domains[b].size(), 0)};
          bool any = false;
          const auto &choices = terminals[ids[b]].choices;
          for (size_t k = 0; k < choices.size(); ++k) {
            ++compatibility_queries;
            ++evaluator.state->predicates;
            evaluator.budget();
            if (!bounds[a][option].meets(bounds[b][k]))
              continue;
            bool conflict = false;
            for (auto m : choice.copper) {
              for (auto other : choices[k].copper) {
                ++compatibility_tests;
                ++evaluator.state->copper_tests;
                if (copper_conflict(*c.db, m, other)) {
                  conflict = true;
                  auto pair = std::minmax(terminals[ids[a]].pad,
                                          terminals[ids[b]].pad);
                  auto &hit = joint_conflicts[{pair.first, pair.second}];
                  hit.first = other;
                  ++hit.second;
                  break;
                }
              }
              if (conflict)
                break;
            }
            if (conflict) {
              mask.words[k / 64] |= uint64_t(1) << (k % 64);
              any = true;
            }
          }
          if (any) {
            compiled_words += mask.words.size();
            entry.masks.push_back(std::move(mask));
          }
        }
        entry.ready = true;
      }
      for (const auto &mask : entry.masks) {
        if (assigned[mask.terminal])
          continue;
        auto &domain = domains[mask.terminal];
        for (size_t k = 0; k < domain.size(); ++k) {
          auto updated = domain[k] & ~mask.words[k];
          if (updated != domain[k]) {
            trail.push_back({mask.terminal, k, a, domain[k]});
            domain[k] = updated;
            ++domain_updates;
          }
        }
      }
    };
    auto next = [&] {
      size_t result = count, size = SIZE_MAX;
      for (size_t a = 0; a < count; ++a)
        if (!assigned[a]) {
          size_t available = 0;
          for (auto word : domains[a])
            available += std::popcount(word);
          if (available < size ||
              (available == size && result < count &&
               neighbors[a].size() > neighbors[result].size())) {
            result = a;
            size = available;
          }
        }
      return std::pair{result, size};
    };
    auto remember = [&](size_t n) {
      if (n > best_count) {
        best_count = n;
        best = selected;
      }
    };
    const auto before = selected;
    size_t greedy_count = 0;
    for (size_t at = 0; at < count; ++at) {
      auto [a, available] = next();
      assigned[a] = true;
      if (!available)
        continue;
      if (++nodes > 50'000) {
        search_exhausted = true;
        break;
      }
      size_t k = 0;
      while (!domains[a][k])
        ++k;
      size_t option = k * 64 + std::countr_zero(domains[a][k]);
      selected[ids[a]] = int32_t(option);
      remember(++greedy_count);
      propagate(a, option);
    }
    undo(0);
    std::fill(assigned.begin(), assigned.end(), false);
    selected = before;
    std::vector<uint64_t> nogood((count + 63) / 64);
    auto domain_reasons = [&](size_t a, std::vector<uint64_t> &reasons) {
      // Only entries still on the trail count. Each names the earlier decision whose
      // chosen copper removed choices. Naming too many decisions only shortens the jump
      // back; it never skips an assignment that could succeed.
      for (const auto &edit : trail)
        if (edit.terminal == a)
          reasons[edit.cause / 64] |= uint64_t(1) << (edit.cause % 64);
    };
    std::function<bool(size_t, size_t, bool)> search =
        [&](size_t depth, size_t n, bool partial) {
          evaluator.budget();
          if (++nodes > 50'000) {
            search_exhausted = true;
            return false;
          }
          remember(n);
          if (depth == count)
            return n == count;
          if (n + count - depth <= best_count)
            return false;
          auto [a, available] = next();
          if (!available && !partial) {
            std::fill(nogood.begin(), nogood.end(), 0);
            domain_reasons(a, nogood);
            return false;
          }
          assigned[a] = true;
          std::vector<uint64_t> reasons(nogood.size());
          for (size_t k = 0; k < domains[a].size(); ++k) {
            auto word = domains[a][k];
            while (word) {
              size_t option = k * 64 + std::countr_zero(word);
              word &= word - 1;
              const auto mark = trail.size();
              selected[ids[a]] = int32_t(option);
              propagate(a, option);
              if (search(depth + 1, n + 1, partial))
                return true;
              undo(mark);
              selected[ids[a]] = -1;
              if (search_exhausted) {
                assigned[a] = false;
                return false;
              }
              if (!partial) {
                if (!(nogood[a / 64] & (uint64_t(1) << (a % 64)))) {
                  ++conflict_backjumps;
                  assigned[a] = false;
                  return false;
                }
                nogood[a / 64] &= ~(uint64_t(1) << (a % 64));
                for (size_t j = 0; j < reasons.size(); ++j)
                  reasons[j] |= nogood[j];
              }
            }
          }
          bool solved = partial && search(depth + 1, n, partial);
          if (!partial) {
            domain_reasons(a, reasons);
            nogood = std::move(reasons);
          }
          assigned[a] = false;
          return solved;
        };
    bool solved = best_count == count;
    if (!solved && !search_exhausted)
      solved = search(0, 0, false);
    if (!solved && !search_exhausted)
      (void)search(0, 0, true);
    joint_complete &= solved;
    selected = best;
  }
  void refine_transition_banks() {
    const auto d=c.db->design;
    std::map<uint32_t,std::vector<size_t>> banks;
    for(size_t i=0;i<terminals.size();++i) {
      const auto &t=terminals[i];const auto pad=d->pads()->Get(t.pad);
      const auto allowed=d->nets()->Get(uint32_t(pad->net()))->allowed_layers() & evaluator.signal_layers;
      if(t.choices.empty() || !(allowed & ~pad->copper_layers()))continue;
      bool transition=false;
      for(const auto &choice:t.choices)
        for(const auto &metal:choice.copper)transition|=metal.drill_nm!=0;
      if(!transition)banks[pad->component()].push_back(i);
    }
    const auto seed_count=evaluator.state->copper.size();
    const auto seed_index=evaluator.state->index;
    auto restore=[&] {
      evaluator.state->copper.resize(seed_count);evaluator.state->index=seed_index;
      copper_owner.resize(seed_count);
    };
    try {
      for(const auto &[component,members]:banks) {
        if(members.size()<2)continue;
        std::set<std::vector<size_t>> orders;
        for(size_t root=0;root<members.size();++root)
          for(bool reverse:{false,true}) {
            auto order=members;if(reverse)std::reverse(order.begin(),order.end());
            auto first=std::find(order.begin(),order.end(),members[root]);
            std::rotate(order.begin(),first,order.end());orders.insert(std::move(order));
          }
        for(const auto &order:orders) {
          restore();
          TransitionBank record;record.component=component;
          for(auto id:order) {
            auto &t=terminals[id];record.pads.push_back(t.pad);
            const auto before=t.choices.size();local_refine(t,true);
            record.added+=uint32_t(t.choices.size()-before);
            if(t.choices.size()==before)continue;
            // This escape stays laid while the next pin searches, so the next one avoids it.
            // The temporary copper is removed afterwards; each new choice is legal on its
            // own, and the selection step still tests them together.
            const auto chosen=std::min_element(t.choices.begin()+before,t.choices.end(),
                [](const auto &a,const auto &b){return a.cost<b.cost;});
            require(commit(*chosen,d->pads()->Get(t.pad)->net(),true,t.pad),
                    "Transition bank refinement failed exact replay");
            ++record.covered;
          }
          transition_banks.push_back(std::move(record));
        }
      }
    } catch(...) {restore();throw;}
    restore();
  }
  // conflict_route and refine_conflicts: members kept in a file of their own.
  #include "package_access_conflict.hpp"
  // ---- Run and report ----
  // run() visits every pad: existing path first, generated choices otherwise; then the
  // optional refinements, the ordering of plane taps, and the selection per group of pads
  // whose choices can interact. report() is the JSON diagnosis.
  void run() {
    initialize();
    auto d = c.db->design;
    try {
      for (uint32_t id = 0; id < d->pads()->size(); ++id) {
        if(!only_pads.empty() && !only_pads.contains(id))continue;
        auto pad = d->pads()->Get(id);
        if (pad->net() < 0)
          continue;
        auto net = uint32_t(pad->net());
        if (c.db->net_offsets[net + 1] - c.db->net_offsets[net] < 2)
          continue;
        evaluator.budget();
        Terminal t;
        t.pad = id;
        terminals.push_back(std::move(t));
        auto &current = terminals.back();
        if (!retained(current))
          generate(current);
      }
      if(trial_transition_banks)refine_transition_banks();
      if(trial_conflict_nodes)refine_conflicts();
      // With plane_taps_first, a pad of a plane net tries its plane taps before its
      // escapes. Selection takes the first choice that fits, in order, so all other
      // choices remain available; none is removed.
      if(plane_taps_first) {
        std::vector<uint8_t> plane_net(d->nets()->size());
        for(auto z:*d->planes())plane_net[z->net()]=1;
        for(auto &t:terminals)
          if(plane_net[uint32_t(d->pads()->Get(t.pad)->net())])
            std::stable_partition(t.choices.begin(),t.choices.end(),[](const auto &choice){return choice.plane>=0;});
      }
      std::vector<size_t> ids;
      selected.assign(terminals.size(), -1);
      best = selected;
      for (size_t i = 0; i < terminals.size(); ++i)
        if (!terminals[i].choices.empty())
          ids.push_back(i);
      std::stable_sort(ids.begin(), ids.end(), [&](auto a, auto b) {
        return terminals[a].choices.size() < terminals[b].choices.size();
      });
      // Pads are grouped by overlapping envelopes; an envelope covers all copper of a
      // pad's choices plus drill and clearance distance. Choices in different groups
      // cannot conflict, so each group is searched on its own with the full effort, and a
      // failure in one group does not reopen another.
      auto rules = d->rules();
      int64_t gap = std::max({rules->clearance_nm(), rules->hole_clearance_nm(),
                              rules->pad_hole_clearance_nm(),
                              rules->same_net_pad_clearance_nm()});
      for (auto n : *d->nets())
        gap = std::max(gap, n->clearance_nm());
      std::vector<Bounds> envelopes(terminals.size());
      std::vector<size_t> parent(terminals.size());
      std::iota(parent.begin(), parent.end(), 0);
      auto root = [&](size_t i) {
        while (parent[i] != i) {
          parent[i] = parent[parent[i]];
          i = parent[i];
        }
        return i;
      };
      for (auto id : ids)
        for (const auto &choice : terminals[id].choices)
          for (auto m : choice.copper)
            envelopes[id].merge(package::bounds(m, gap));
      for (size_t i = 0; i < ids.size(); ++i)
        for (size_t j = 0; j < i; ++j)
          if (envelopes[ids[i]].meets(envelopes[ids[j]]))
            parent[root(ids[i])] = root(ids[j]);
      std::map<size_t, std::vector<size_t>> groups;
      for (auto id : ids)
        groups[root(id)].push_back(id);
      joint_complete = true;
      for (const auto &[key, group] : groups) {
        (void)key;
        std::vector<uint32_t> members;
        for (auto id : group)
          members.push_back(terminals[id].pad);
        joint_groups.push_back(std::move(members));
        best_count = 0;
        best = selected;
        select_compiled(group);
        evaluator.state->copper = c.routing->copper;
        evaluator.state->index = c.routing->index;
        for (size_t id = 0; id < selected.size(); ++id)
          if (selected[id] >= 0)
            require(commit(terminals[id].choices[size_t(selected[id])],
                           d->pads()->Get(terminals[id].pad)->net(), true,
                           terminals[id].pad),
                    "Independent access groups conflict during exact replay");
        if (search_exhausted)
          break;
      }
      for (size_t i = 0; i < terminals.size(); ++i) {
        terminals[i].selected = best[i];
        if (best[i] >= 0)
          terminals[i].kind = "proposed-channel";
        else if (terminals[i].kind == "uncovered" && !search_exhausted) {
          const auto initial = terminals[i].choices.size();
          local_refine(terminals[i]);
          if (terminals[i].choices.size() > initial) {
            auto choice = initial;
            for (size_t j = initial + 1; j < terminals[i].choices.size(); ++j)
              if (terminals[i].choices[j].cost <
                  terminals[i].choices[choice].cost)
                choice = j;
            require(commit(terminals[i].choices[choice],
                           d->pads()->Get(terminals[i].pad)->net(), true),
                    "Local package refinement failed joint replay");
            best[i] = selected[i] = terminals[i].selected = int32_t(choice);
            terminals[i].kind = "proposed-channel";
          }
        }
      }
      joint_complete =
          std::all_of(terminals.begin(), terminals.end(), [](const auto &t) {
            return t.choices.empty() || t.selected >= 0;
          });
    } catch (const Stop &) {
      complete = false;
    }
  }
  std::pair<uint32_t,uint32_t> plane_terminal_count() const {
    const auto d=c.db->design;
    std::vector<uint8_t> plane_net(d->nets()->size());
    for(auto z:*d->planes())plane_net[z->net()]=1;
    uint32_t total=0,tapped=0;
    for(const auto &t:terminals)
      if(plane_net[uint32_t(d->pads()->Get(t.pad)->net())]) {
        ++total;
        tapped+=t.kind=="retained-plane-boundary" || (t.selected>=0 && t.choices[size_t(t.selected)].plane>=0);
      }
    return {total,tapped};
  }
  std::string report(bool details = true) const {
    const auto d = c.db->design;
    std::ostringstream out;
    size_t retained_count = 0, plane_count = 0, proposed = 0, uncovered = 0,
           proposed_taps = 0;
    for (const auto &t : terminals) {
      retained_count += t.kind == "retained-terminal-tree";
      plane_count += t.kind == "retained-plane-boundary";
      if (t.selected >= 0) {
        proposed += t.choices[size_t(t.selected)].plane < 0;
        proposed_taps += t.choices[size_t(t.selected)].plane >= 0;
      }
      uncovered += t.kind == "uncovered";
    }
    out << "{\"version\":1,\"physical_digest\":\"" << c.digest()
        << "\",\"source_board_sha256\":\"" << source_board
        << "\",\"enumeration_complete\":" << (complete ? "true" : "false")
        << ",\"joint_selection_complete\":"
        << (joint_complete ? "true" : "false") << ",\"joint_search_exhausted\":"
        << (search_exhausted ? "true" : "false")
        << ",\"geometry_committed\":false,\"gate_c_pass\":false,\"retained_"
           "terminal_witnesses\":"
        << retained_count << ",\"retained_plane_boundaries\":" << plane_count
        << ",\"proposed_channels\":" << proposed
        << ",\"proposed_plane_taps\":" << proposed_taps
        << ",\"uncovered\":" << uncovered << ",\"offered_patterns\":" << offered
        << ",\"joint_search_nodes\":" << nodes
        << ",\"compatibility_queries\":" << compatibility_queries
        << ",\"compatibility_copper_tests\":" << compatibility_tests
        << ",\"compiled_options\":" << compiled_options
        << ",\"compiled_conflict_words\":" << compiled_words
        << ",\"domain_word_updates\":" << domain_updates
        << ",\"conflict_backjumps\":" << conflict_backjumps
        << ",\"transition_bank_patterns\":" << transition_banks.size()
        << ",\"fanout_distance_multiplier\":" << fanout_distance_multiplier
        << ",\"plane_taps_first\":" << (plane_taps_first?"true":"false")
        << ",\"plane_terminals\":" << plane_terminal_count().first
        << ",\"plane_terminals_tapped\":" << plane_terminal_count().second
        << ",\"conflict_search\":{\"node_limit_per_bank\":" << trial_conflict_nodes
        << ",\"nodes\":" << conflict_nodes << ",\"reroutes\":" << conflict_reroutes
        << ",\"solutions\":" << conflict_solutions << ",\"targets\":" << conflict_targets
        << ",\"timeouts\":" << conflict_timeouts << ",\"seconds\":" << conflict_seconds
        << (details ? ",\"banks\":[" : ",\"bank_record_ids\":[");
    for(size_t i=0;i<conflict_banks.size();++i) {
      if(i)out << ',';
      if (details) out << conflict_banks[i];
      else out << i;
    }
    out << "],\"coverage\":\"bounded conservative obstacle branches; no infeasibility proof\"}"
        << ",\"guide_feedback_key\":\"" << feedback_key
        << "\",\"guide_feedback_objects\":" << feedback.size()
        << ",\"joint_policy\":\"cached-exact-conflict-domains; "
           "conflict-directed-backjump; full-assignment-first; exact replay; "
           "greedy partial fallback; unchanged "
           "50000-node budget\",\"native_s\":"
        << std::chrono::duration<double>(std::chrono::steady_clock::now() -
                                         evaluator.start)
               .count()
        << ",\"diagnostic_detail\":\"" << (details ? "full" : "summary")
        << "\",\"terminals\":[";
    auto choice = [&](const Choice &p) {
      out << "{\"pattern\":";
      package::write_text(out, p.pattern);
      out << ",\"exploration_cost_nm\":" << p.cost
          << ",\"guide_conflicting_nets\":" << p.guide_conflicts
          << ",\"guide_distance_nm\":" << p.guide_distance_nm
          << ",\"copper\":[";
      for (size_t i = 0; i < p.copper.size(); ++i) {
        if (i)
          out << ',';
        package::write_metal(out, p.copper[i]);
      }
      out << "],\"plane\":" << p.plane << ",\"channel\":";
      if (p.plane >= 0)
        out << "null";
      else
        package::write_metal(out, p.channel);
      out << '}';
    };
    for (size_t i = 0; i < terminals.size(); ++i) {
      const auto &t = terminals[i];
      if (i)
        out << ',';
      out << "{\"pad\":" << t.pad << ",\"kind\":";
      package::write_text(out, t.kind);
      out << ",\"target_pad\":" << t.target << ",\"plane\":" << t.plane
          << ",\"contact_path\":[";
      for (size_t j = 0; j < t.path.size(); ++j) {
        if (j)
          out << ',';
        out << t.path[j];
      }
      out << "],\"selected\":" << t.selected
          << ",\"local_refinement\":{\"status\":";
      package::write_text(out, t.local_status);
      out << ",\"targets\":" << t.local_targets
          << ",\"expansions\":" << t.local_expansions
          << ",\"grid_nm\":" << t.local_grid_nm
          << ",\"window_radius_nm\":3000000}";
      size_t own_rejections = 0, neighbor_rejections = 0;
      for (const auto &f : t.failures) {
        if (f.kind == "pad" && f.object < d->pads()->size()) {
          if (d->pads()->Get(f.object)->component() == d->pads()->Get(t.pad)->component())
            ++own_rejections;
          else ++neighbor_rejections;
        }
      }
      out << ",\"own_package_pad_rejections\":" << own_rejections
          << ",\"neighbor_pad_rejections\":" << neighbor_rejections;
      if (!details) {
        out << ",\"alternative_count\":" << t.choices.size()
            << ",\"failed_alternative_count\":" << t.failures.size()
            << ",\"selected_pattern\":";
        if (t.selected >= 0) package::write_text(out, t.choices[size_t(t.selected)].pattern);
        else out << "null";
        std::map<std::string, size_t> failures;
        for (const auto &f : t.failures) ++failures[f.kind];
        out << ",\"failure_counts\":{";
        bool first_failure = true;
        for (const auto &[kind, count] : failures) {
          if (!first_failure) out << ',';
          first_failure = false;
          package::write_text(out, kind);
          out << ':' << count;
        }
        out << "}}";
        continue;
      }
      out << ",\"alternatives\":[";
      for (size_t j = 0; j < t.choices.size(); ++j) {
        if (j)
          out << ',';
        choice(t.choices[j]);
      }
      out << "],\"failed_alternatives\":[";
      for (size_t j = 0; j < t.failures.size(); ++j) {
        if (j)
          out << ',';
        auto &f = t.failures[j];
        out << "{\"kind\":";
        package::write_text(out, f.kind);
        out << ",\"object\":" << f.object << ",\"proposal\":";
        choice(f.choice);
        out << '}';
      }
      out << "]}";
    }
    out << "],\"joint_groups\":[";
    for (size_t i = 0; i < joint_groups.size(); ++i) {
      if (i)
        out << ',';
      out << '[';
      for (size_t j = 0; j < joint_groups[i].size(); ++j) {
        if (j)
          out << ',';
        out << joint_groups[i][j];
      }
      out << ']';
    }
    out << "],\"joint_conflicts\":[";
    bool first = true;
    for (const auto &[pads, hit] : joint_conflicts) {
      if (!first)
        out << ',';
      first = false;
      out << "{\"first_pad\":" << pads.first
          << ",\"second_pad\":" << pads.second
          << ",\"rejected_candidates\":" << hit.second;
      if (details) {
        out << ",\"sample_blocker\":";
        package::write_metal(out, hit.first);
      }
      out << '}';
    }
    out << "],\"joint_groups_basis\":\"Pattern-envelope components; local "
           "refinement and exchanges check the complete shared "
           "scene\",\"scope\":\"Retained exact contact paths and joint local "
           "proposals; generated channels require ownership, realization and "
           "independent KiCad acceptance. Plane boundaries do not certify "
           "individual thermal attachment.\"}";
    return out.str();
  }
};
} // namespace package_access

// ---- Part 4: stored state ----
// What a candidate keeps about access: per pad a witness (the kind of access and the path of
// pads and copper that proves it), and the escapes laid by realize() with the pad they serve.
struct AccessPathObject {
  uint32_t pad = none;
  std::optional<pcbdc_copper> copper;
};
struct AccessWitness {
  uint32_t pad = none, target = none, alternatives = 0;
  int32_t plane = -1;
  std::string kind;
  std::vector<AccessPathObject> path;
  std::optional<pcbdc_copper> channel;
};
struct PackageAccessState {
  std::string source_physical, source_board, poses;
  bool active = true;
  std::vector<AccessWitness> witnesses;
  std::vector<std::pair<uint32_t, pcbdc_copper>> owned;
};
// ---- Part 5: operations on a candidate ----
// realize() runs a Work, lays the selected choices and stores the new state; validate() checks
// a stored state against the current copper; capture_escapes() turns laid escapes into a
// package plan; negotiate() and feedback() re-plan access locally.
namespace package_access {
inline uint32_t required_version(const PackageAccessState &s) {
  std::set<uint32_t> owned;
  for (auto [pad, m] : s.owned) {
    (void)m;
    owned.insert(pad);
  }
  for (const auto &w : s.witnesses)
    if (owned.contains(w.pad) && w.kind != "realized-channel")
      return 2;
  return 1;
}
inline uint64_t capture_escapes(Candidate &c, const uint32_t *components,
                                size_t count, double seconds,
                                size_t *canonicalized = nullptr) {
  Candidate staged = c;
  return package::bounded(seconds, [&](auto &deadline) {
    package::current(c);
    require(components && count && count <= 16,
            "Invalid checked bank component scope");
    Bounds bank;
    std::set<int32_t> nets;
    for (size_t i = 0; i < count; ++i) {
      require(components[i] < c.db->design->components()->size(),
              "Invalid checked bank component");
      auto component = c.db->design->components()->Get(components[i]);
      for (uint32_t p = component->first_pad();
           p < component->first_pad() + component->pad_count(); ++p) {
        auto raw = c.db->design->pads()->Get(p);
        auto at = c.pad(p);
        const auto halo =
            std::max(raw->size()->x(), raw->size()->y()) / 2 + 2'500'000;
        bank.merge({at.x - halo, at.y - halo, at.x + halo, at.y + halo});
        nets.insert(raw->net());
      }
    }
    std::set<CopperKey> protected_copper, seen;
    if (c.packages)
      for (const auto &plan : c.packages->plans)
        if (plan.active)
          for (auto m : plan.owned)
            protected_copper.insert(copper_key(m));
    if (c.access)
      for (auto [pad, m] : c.access->owned) {
        (void)pad;
        protected_copper.insert(copper_key(m));
      }
    const auto planes = declared_plane_nets(*c.db);
    std::vector<pcbdc_copper> canonical;
    size_t duplicates = 0;
    for (auto m : c.routing->copper) {
      deadline.check();
      const auto key = copper_key(m);
      const bool local = nets.contains(m.net) && !planes[uint32_t(m.net)] &&
                         package::inside(bank, {m.x1, m.y1}) &&
                         package::inside(bank, {m.x2, m.y2}) &&
                         !protected_copper.contains(key);
      if (local && !seen.insert(key).second)
        ++duplicates;
      else
        canonical.push_back(m);
    }
    if (duplicates)
      staged.routing = package::geometry_state(
          staged, canonical, "checked-identical-conductor-canonicalization");
    const auto id = package::capture(staged, components, count, deadline, &c);
    auto store = std::make_shared<PackageStore>(*staged.packages);
    auto &plan = package::find(*store, id);
    plan.escape_capture = true;
    store->version = 3;
    auto metal = staged.routing->copper;
    std::set<CopperKey> protected_keys, claimed;
    for (const auto &other : store->plans)
      if (other.active && other.id != id)
        for (auto m : other.owned)
          protected_keys.insert(copper_key(m));
    if (c.access)
      for (auto [pad, m] : c.access->owned) {
        (void)pad;
        protected_keys.insert(copper_key(m));
      }
    std::vector<PackageMigration> extensions;
    const auto initial = plan.migrations.size();
    for (auto m : plan.base_owned)
      claimed.insert(copper_key(m));
    auto multiplicity = [&](CopperKey key) {
      return std::count_if(metal.begin(), metal.end(),
                           [&](auto m) { return copper_key(m) == key; });
    };
    for (size_t i = 0; i < initial; ++i) {
      deadline.check();
      auto migration = plan.migrations[i];
      auto trace = migration.prefix;
      if (migration.remainder) {
        trace.x2 = migration.remainder->x2;
        trace.y2 = migration.remainder->y2;
      }
      const bool extend_full =
          package::inside(plan.region, {trace.x2, trace.y2}) &&
          std::hypot(double(trace.x2 - trace.x1),
                     double(trace.y2 - trace.y1)) <= 12'000'000;
      if (extend_full) {
        if (migration.remainder) {
          const auto head = copper_key(migration.prefix),
                     tail = copper_key(*migration.remainder);
          if (multiplicity(head) != 1 || multiplicity(tail) != 1)
            continue;
          auto it = std::find_if(metal.begin(), metal.end(),
                                 [&](auto m) { return copper_key(m) == head; });
          *it = trace;
          std::erase_if(metal, [&](auto m) { return copper_key(m) == tail; });
          claimed.erase(head);
          claimed.insert(copper_key(trace));
        }
        migration.prefix = trace;
        migration.remainder.reset();
        migration.rooted_path = {trace};
        // Ownership covers the original track as a whole, not a piece generated to replace it.
        migration.original = trace;
        plan.migrations[i] = migration;
        plan.base_owned[i] = plan.owned[i] = trace;
      }
      std::vector<std::pair<std::vector<pcbdc_copper>, double>> pending{
          {{migration.prefix},
           std::hypot(double(migration.prefix.x2 - migration.prefix.x1),
                      double(migration.prefix.y2 - migration.prefix.y1))},
          {{}, 0}};
      while (!pending.empty()) {
        deadline.check();
        auto [path, length] = std::move(pending.back());
        pending.pop_back();
        if (path.size() >= 8 || (!path.empty() && path.back().drill_nm))
          continue;
        const auto end = path.empty()
                             ? staged.pad(migration.pad)
                             : pcbdc_point{path.back().x2, path.back().y2};
        const auto layers =
            path.empty()
                ? staged.db->design->pads()->Get(migration.pad)->copper_layers()
                : path.back().layers;
        bool boundary = false;
        for (uint32_t pad = 0; pad < staged.db->design->pads()->size(); ++pad) {
          if (package::has(plan.terminals, pad))
            continue;
          auto at = staged.pad(pad);
          if (at.x == end.x && at.y == end.y &&
              staged.db->design->pads()->Get(pad)->net() == trace.net) {
            boundary = true;
            break;
          }
        }
        if (boundary)
          continue;
        for (auto m : metal) {
          const auto key = copper_key(m);
          if (m.net != trace.net || !(m.layers & layers) ||
              claimed.contains(key) || protected_keys.contains(key) ||
              multiplicity(key) != 1)
            continue;
          if (m.x1 != end.x || m.y1 != end.y) {
            if (m.x2 != end.x || m.y2 != end.y)
              continue;
            std::swap(m.x1, m.x2);
            std::swap(m.y1, m.y2);
          }
          if (!package::inside(plan.region, {m.x2, m.y2}))
            continue;
          const auto distance =
              length + std::hypot(double(m.x2 - m.x1), double(m.y2 - m.y1));
          if (distance > 12'000'000)
            continue;
          auto branch = path;
          branch.push_back(m);
          claimed.insert(key);
          PackageMigration extension{migration.pad, m, m, {}};
          extension.rooted_path = branch;
          extensions.push_back(std::move(extension));
          require(initial + extensions.size() <= package::max_owned,
                  "Rooted bank ownership budget exceeded");
          pending.push_back({std::move(branch), distance});
        }
      }
    }
    for (const auto &m : extensions) {
      plan.migrations.push_back(m);
      plan.base_owned.push_back(m.prefix);
      plan.owned.push_back(m.prefix);
    }
    store->version = package::required_version(*store);
    require(plan.owned.size() <= package::max_owned,
            "Attached-via ownership budget exceeded");
    auto state =
        package::geometry_state(staged, metal, "checked-package-via-migration");
    auto before = package::graph(c, *c.routing, deadline),
         after = package::graph(staged, *state, deadline);
    package::preserve(c, *before, *state, *after);
    package::bind_graph(staged, *state, after);
    staged.routing = state;
    plan.contacts = package::contacts(staged, plan, deadline);
    plan.dependency = package::dependency(staged, plan);
    Hash lineage;
    package::text_hash(lineage, plan.lineage);
    package::text_hash(lineage, "checked-attached-via-migration-v3");
    for (auto m : plan.base_owned)
      package::metal_hash(lineage, m);
    plan.lineage = lineage.finish();
    staged.packages = store;
    package::bind_authority(staged, *state);
    access_routing_change(staged);
    package::validate_store(staged, *store);
    deadline.check();
    c = std::move(staged);
    if (canonicalized)
      *canonicalized = duplicates;
    return id;
  });
}
inline std::string identity(const PackageAccessState &s) {
  Hash h;
  for (auto value : {s.source_physical, s.source_board, s.poses})
    package::text_hash(h, value);
  h.integer(s.active);
  h.integer(s.witnesses.size());
  for (const auto &w : s.witnesses) {
    h.integer(w.pad);
    h.integer(w.target);
    h.integer(uint32_t(w.plane));
    h.integer(w.alternatives);
    package::text_hash(h, w.kind);
    h.integer(w.path.size());
    for (const auto &p : w.path) {
      h.integer(p.pad);
      h.integer(bool(p.copper));
      if (p.copper)
        package::metal_hash(h, *p.copper);
    }
    h.integer(bool(w.channel));
    if (w.channel)
      package::metal_hash(h, *w.channel);
  }
  h.integer(s.owned.size());
  for (auto [pad, m] : s.owned) {
    h.integer(pad);
    package::metal_hash(h, m);
  }
  return h.finish();
}
inline bool plane_boundary(const Candidate &c, int32_t plane,
                           const AccessPathObject &node) {
  auto d = c.db->design;
  if (plane < 0 || uint32_t(plane) >= d->planes()->size())
    return false;
  auto z = d->planes()->Get(uint32_t(plane));
  auto inside = [&](pcbdc_point p) {
    if (!geo::polygon_inside(geo::point(p), geo::loop(z->outline())))
      return false;
    for (auto hole : *z->holes())
      if (geo::polygon_inside(geo::point(p), geo::loop(hole)))
        return false;
    return true;
  };
  if (node.copper)
    return node.copper->net == int32_t(z->net()) &&
           (node.copper->layers & (uint32_t(1) << z->layer())) &&
           (inside({node.copper->x1, node.copper->y1}) ||
            inside({node.copper->x2, node.copper->y2}));
  auto p = d->pads()->Get(node.pad);
  return p->net() == int32_t(z->net()) &&
         (p->copper_layers() & (uint32_t(1) << z->layer())) &&
         inside(c.pad(node.pad));
}
inline void validate(const Candidate &c, const PackageAccessState &s) {
  auto d = c.db->design;
  require(c.routing && package::hex(s.source_physical) &&
              package::hex(s.source_board) && package::hex(s.poses),
          "Invalid access source identity");
  require(s.witnesses.size() <= d->pads()->size() && s.owned.size() <= 10'000,
          "Access payload budget exceeded");
  std::vector<uint32_t> required;
  for (uint32_t id = 0; id < d->pads()->size(); ++id) {
    auto n = d->pads()->Get(id)->net();
    if (n >= 0 &&
        c.db->net_offsets[uint32_t(n) + 1] - c.db->net_offsets[uint32_t(n)] > 1)
      required.push_back(id);
  }
  require(s.witnesses.size() == required.size(),
          "Incomplete access obligation ledger");
  const bool live = s.active && s.poses == c.pose_digest();
  std::map<CopperKey, std::vector<uint32_t>> metals;
  for (uint32_t i = 0; i < c.routing->copper.size(); ++i)
    metals[copper_key(c.routing->copper[i])].push_back(
        uint32_t(d->pads()->size()) + i);
  std::shared_ptr<Connectivity> graph;
  if (live) {
    graph = audit_connectivity(c, *c.routing, false);
    require(graph->verified, "Access contact audit incomplete");
  }
  size_t payload = 0;
  for (size_t i = 0; i < required.size(); ++i) {
    const auto &w = s.witnesses[i];
    require(w.pad == required[i], "Duplicate/missing access obligation");
    auto raw = d->pads()->Get(w.pad);
    require(w.path.size() <= d->pads()->size() + c.routing->copper.size() &&
                w.alternatives <= 100'000,
            "Invalid access witness size");
    payload += w.path.size();
    require(payload <= 262'144, "Access witness memory budget exceeded");
    if (w.kind == "uncovered") {
      require(w.path.empty() && !w.channel && w.target == none && w.plane == -1,
              "Uncovered terminal has a false witness");
      continue;
    }
    require(w.kind == "retained-terminal-tree" ||
                w.kind == "retained-plane-boundary" ||
                w.kind == "realized-channel",
            "Unknown required access witness kind");
    require(!w.path.empty() && w.path.front().pad == w.pad &&
                !w.path.front().copper,
            "Access witness lacks its physical terminal root");
    for (const auto &p : w.path) {
      require((p.pad != none) != bool(p.copper),
              "Ambiguous access path object");
      uint32_t vertex = p.pad;
      if (p.copper) {
        package::validate_metal(c, *p.copper);
        require(p.copper->net == raw->net(), "Access witness changes net");
        if (live) {
          auto it = metals.find(copper_key(*p.copper));
          require(it != metals.end(), "Routing would remove a retained access "
                                      "witness; rebuild joint access first");
          vertex = it->second.front();
        }
      } else
        require(p.pad < d->pads()->size() &&
                    d->pads()->Get(p.pad)->net() == raw->net(),
                "Invalid access path terminal");
      if (live)
        require(graph->components[vertex] == graph->components[w.pad],
                "Access path is not rooted in its terminal component");
    }
    if (w.kind == "retained-terminal-tree")
      require(w.target < d->pads()->size() &&
                  d->pads()->Get(w.target)->component() != raw->component() &&
                  w.path.back().pad == w.target,
              "Access boundary is not an external terminal");
    if (w.kind == "retained-plane-boundary" && live)
      require(plane_boundary(c, w.plane, w.path.back()),
              "Access witness misses its declared plane region");
    if (w.kind == "realized-channel") {
      require(w.channel && w.path.back().copper &&
                  copper_key(*w.channel) == copper_key(*w.path.back().copper) &&
                  !w.channel->drill_nm &&
                  std::hypot(double(w.channel->x2 - w.channel->x1),
                             double(w.channel->y2 - w.channel->y1)) >= 599'998,
              "Missing exact short channel witness");
      auto n = d->nets()->Get(uint32_t(raw->net()));
      if (live) {
        auto page = c.spatial(raw->component() / page_size);
        const auto &pad = page->prepared[w.pad - page->first_pad];
        auto local = [&](int64_t x, int64_t y) {
          auto dx = x - pad.x, dy = y - pad.y;
          return geo::Point{pad.cs * dx - pad.sn * dy,
                            pad.sn * dx + pad.cs * dy};
        };
        require(
            geo::segment_rectangle(local(w.channel->x1, w.channel->y1),
                                   local(w.channel->x2, w.channel->y2),
                                   pad.hx - pad.corner, pad.hy - pad.corner) >=
                geo::square(pad.corner + geo::Real(w.channel->width_nm) / 2 +
                            n->clearance_nm()),
            "Channel witness has not left its terminal clearance envelope");
      }
      uint32_t allowed = n->allowed_layers();
      for (auto z : *d->planes())
        if (int32_t(z->net()) == raw->net())
          allowed |= uint32_t(1) << z->layer();
      for (const auto &p : w.path)
        if (p.copper && !p.copper->drill_nm)
          require(p.copper->width_nm >= n->width_nm() &&
                      !(p.copper->layers & ~allowed),
                  "Access width/layer policy violation");
    }
  }
  std::set<CopperKey> unique;
  for (auto [pad, m] : s.owned) {
    require(std::binary_search(required.begin(), required.end(), pad) &&
                m.net == d->pads()->Get(pad)->net() &&
                unique.insert(copper_key(m)).second,
            "Invalid access ownership");
    package::validate_metal(c, m);
    const auto &w = s.witnesses[size_t(
        std::lower_bound(required.begin(), required.end(), pad) -
        required.begin())];
    require((w.kind == "realized-channel" ||
             w.kind == "retained-plane-boundary") &&
                std::any_of(w.path.begin(), w.path.end(),
                            [&](const auto &node) {
                              return node.copper &&
                                     copper_key(*node.copper) == copper_key(m);
                            }),
            "Owned access copper is absent from its terminal witness");
    auto net = d->nets()->Get(uint32_t(m.net));
    require(m.drill_nm ||
                (m.width_nm >= net->width_nm() &&
                 !(m.layers & ~net->allowed_layers())),
            "Owned access copper violates original width/layer policy");
    require(metals.contains(copper_key(m)),
            "Routing would discard owned access copper; rebuild joint access first");
    require(metals[copper_key(m)].size() == 1,
            "Routing would duplicate owned access copper; reuse its existing record");
  }
  if (c.packages)
    for (const auto &plan : c.packages->plans)
      if (plan.active)
        for (auto m : plan.owned)
          require(!unique.contains(copper_key(m)),
                  "Access and package plans claim the same copper");
}
inline std::string realize(Candidate &c, double seconds,
                           const Candidate *checked_origin = nullptr,
                           bool trial_transition_banks = false,
                           uint32_t trial_conflict_nodes = 0,
                           const std::set<uint32_t> &scope = {},
                           const std::map<uint32_t,std::vector<Goal>> &boundary_goals = {},
                           bool plane_taps_first = false,
                           bool diagnostic_details = true,
                           double fanout_distance_multiplier = 1) {
  require(std::isfinite(fanout_distance_multiplier) && fanout_distance_multiplier >= .5 &&
          fanout_distance_multiplier <= 3, "Invalid fanout distance multiplier");
  package::current(checked_origin ? *checked_origin : c);
  if (checked_origin)
    require(c.db == checked_origin->db &&
                c.pose_digest() == checked_origin->pose_digest() &&
                c.repair_contract &&
                c.repair_contract->digest ==
                    checked_origin->repair_contract->digest &&
                c.routing &&
                c.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT,
            "Invalid private package/access transaction origin");
  Candidate base = c;
  auto before = audit_connectivity(c, *c.routing, false);
  require(before->verified, "Source access contact audit incomplete");
  if (c.access) {
    validate(c, *c.access);
    std::set<CopperKey> remove;
    for (auto [pad, m] : c.access->owned) {
      if(scope.empty() || scope.contains(pad))remove.insert(copper_key(m));
    }
    std::vector<pcbdc_copper> kept;
    for (auto m : c.routing->copper)
      if (!remove.contains(copper_key(m)))
        kept.push_back(m);
    base.routing = package::geometry_state(c, kept, "access-private-seed");
  }
  base.repair_contract.reset();
  base.access.reset();
  Work work(base, seconds, c.repair_contract ? c.repair_contract->board_sha256 : std::string());
  work.trial_transition_banks=trial_transition_banks;
  work.trial_conflict_nodes=trial_conflict_nodes;
  work.plane_taps_first=plane_taps_first;
  work.fanout_distance_multiplier=fanout_distance_multiplier;
  work.only_pads=scope;
  work.required_goals=boundary_goals;
  work.run();
  require(work.complete,
          "Access enumeration budget exhausted; transaction rolled back");
  // The copper is built again from the best selection found, not taken from the search's last state.
  work.evaluator.state->copper = base.routing->copper;
  work.evaluator.state->index = base.routing->index;
  auto store = std::make_shared<PackageAccessState>();
  if(!scope.empty() && c.access && c.access->active) {
    // A run for some pads only keeps the access of all other pads. When no access state
    // exists yet, it starts a new one for those pads.
    *store=*c.access;
    std::erase_if(store->owned,[&](const auto &entry){return scope.contains(entry.first);});
    std::erase_if(store->witnesses,[&](const auto &w){return scope.contains(w.pad);});
  }
  store->source_physical =
      checked_origin ? checked_origin->digest() : c.digest();
  store->source_board = c.repair_contract ? c.repair_contract->board_sha256 : std::string();
  store->poses = c.pose_digest();
  std::set<CopperKey> present;
  for (auto m : base.routing->copper)
    present.insert(copper_key(m));
  for (const auto &t : work.terminals) {
    AccessWitness w;
    w.pad = t.pad;
    w.target = t.target;
    w.plane = t.plane;
    w.kind = t.kind;
    w.alternatives = uint32_t(t.choices.size());
    for (auto vertex : t.path) {
      if (vertex < base.db->design->pads()->size())
        w.path.push_back({vertex, {}});
      else
        w.path.push_back(
            {none,
             base.routing->copper[vertex - base.db->design->pads()->size()]});
    }
    if (t.selected >= 0) {
      const auto &choice = t.choices[size_t(t.selected)];
      w.kind = choice.plane >= 0 ? "retained-plane-boundary" : "realized-channel";
      w.plane = choice.plane;
      if (choice.plane < 0)
        w.channel = choice.channel;
      w.path.push_back({t.pad, {}});
      for (auto m : choice.copper) {
        w.path.push_back({none, m});
        if (present.insert(copper_key(m)).second) {
          Choice single;
          single.copper.push_back(m);
          require(work.commit(single, m.net, true),
                  "Joint access selection failed exact replay");
          store->owned.push_back({t.pad, m});
        }
      }
    }
    store->witnesses.push_back(std::move(w));
  }
  std::sort(store->witnesses.begin(),store->witnesses.end(),
            [](const auto &a,const auto &b){return a.pad<b.pad;});
  if (!scope.empty()) {
    // Pads outside the scope are recorded as "uncovered", so the state lists every pad
    // and validate() accepts it.
    const auto design = c.db->design;
    std::vector<AccessWitness> full;
    size_t i = 0;
    for (uint32_t id = 0; id < design->pads()->size(); ++id) {
      const auto n = design->pads()->Get(id)->net();
      if (n < 0 || c.db->net_offsets[uint32_t(n) + 1] - c.db->net_offsets[uint32_t(n)] <= 1)
        continue;
      while (i < store->witnesses.size() && store->witnesses[i].pad < id)
        ++i;
      if (i < store->witnesses.size() && store->witnesses[i].pad == id) {
        full.push_back(std::move(store->witnesses[i++]));
      } else {
        AccessWitness w;
        w.pad = id;
        w.kind = "uncovered";
        full.push_back(std::move(w));
      }
    }
    store->witnesses = std::move(full);
  }
  auto state = package::geometry_state(c, work.evaluator.state->copper,
                                       "joint-package-access-realization");
  auto after = audit_connectivity(c, *state, false);
  require(after->verified, "Access realization contact audit incomplete");
  package::preserve(c, *before, *state, *after);
  package::bind_graph(c, *state, after);
  Candidate staged = c;
  staged.routing = state;
  staged.access = store;
  staged.global_plan.reset();
  staged.channel_resources.reset();
  validate(staged, *store);
  Hash key;
  package::text_hash(key, state->evaluation_key);
  package::text_hash(key, identity(*store));
  state->evaluation_key = key.finish();
  work.evaluator.budget();
  std::string diagnosis = work.report(diagnostic_details);
  work.evaluator.budget();
  c = std::move(staged);
  return diagnosis;
}

#include "package_access_feedback.hpp"

// Lays an access for the target pad first, then re-routes the owned path of a package plan
// from its root pad around it. Works on a copy; the candidate is replaced only after the
// boundary contacts, the pad groups and both stored states have been validated.
inline std::string negotiate(Candidate &c, uint64_t id, uint32_t root,
                             uint32_t target, double seconds) {
  package::current(c);
  require(c.access && c.access->active && c.packages,
          "Joint bank repair needs current access and package ownership");
  validate(c, *c.access);
  package::validate_store(c, *c.packages);
  package::Deadline deadline(std::min(30.0, seconds));
  const auto &plan = package::find(*c.packages, id);
  require(plan.active && package::owned_present(c, plan) &&
              package::has(plan.terminals, root),
          "Joint bank root lacks active ownership");
  const auto d = c.db->design;
  require(target < d->pads()->size() && d->pads()->Get(target)->net() >= 0 &&
              d->pads()->Get(target)->net() != d->pads()->Get(root)->net() &&
              package::inside(plan.region, c.pad(target)),
          "Invalid joint bank access target");
  const auto net = d->pads()->Get(root)->net();
  const auto source_graph = package::graph(c, *c.routing, deadline);
  const auto current = package::keys(plan.owned);
  std::vector<pcbdc_copper> removed_metal;
  const auto np = d->pads()->size();
  for (size_t i = 0; i < c.routing->copper.size(); ++i) {
    auto m = c.routing->copper[i];
    if (m.net == net && current.contains(copper_key(m)) &&
        source_graph->components[np + i] == source_graph->components[root])
      removed_metal.push_back(m);
  }
  require(!removed_metal.empty(),
          "No current owned copper in the requested bank terminal component");
  const auto removed = package::keys(removed_metal);
  const auto width = d->nets()->Get(uint32_t(net))->width_nm();
  for (auto m : removed_metal) {
    require(current.contains(copper_key(m)),
            "Rooted bank path already replaced; no current removal authority");
    require(m.drill_nm || m.width_nm == width,
            "Joint maze does not support a wider retained path");
    if (m.drill_nm)
      require(m.width_nm == d->rules()->via_diameter_nm() &&
                  m.drill_nm == d->rules()->via_drill_nm(),
              "Joint maze does not support a larger retained via");
  }
  std::vector<pcbdc_copper> kept;
  for (auto m : c.routing->copper)
    if (!removed.contains(copper_key(m)))
      kept.push_back(m);
  auto physical_keys = [](const std::vector<pcbdc_copper> &metal) {
    std::set<CopperKey> result;
    for (auto m : metal)
      result.insert(copper_key(m));
    return result;
  };
  Candidate base = c;
  base.packages.reset();
  base.access.reset();
  base.repair_contract.reset();
  base.global_plan.reset();
  base.channel_resources.reset();
  base.routing =
      package::geometry_state(base, kept, "joint-bank-private-workspace");
  std::set<uint32_t> neighbors;
  {
    Work probe(base, seconds, c.repair_contract ? c.repair_contract->board_sha256 : std::string());
    probe.initialize();
    Terminal requested;
    requested.pad = target;
    probe.generate(requested);
    std::map<CopperKey, uint32_t> generated;
    for (auto [pad, m] : c.access->owned)
      generated[copper_key(m)] = pad;
    for (const auto &failure : requested.failures)
      if (failure.kind == "copper" && failure.object < kept.size()) {
        auto it = generated.find(copper_key(kept[failure.object]));
        if (it != generated.end() && it->second != target &&
            package::inside(plan.region, c.pad(it->second)))
          neighbors.insert(it->second);
      }
  }
  deadline.check();
  require(neighbors.size() <= 4,
          "Joint bank generated-neighbor scope exceeds four terminals");
  std::set<CopperKey> release;
  for (auto [pad, m] : c.access->owned)
    if (neighbors.contains(pad))
      release.insert(copper_key(m));
  std::erase_if(kept, [&](auto m) { return release.contains(copper_key(m)); });
  base.routing =
      package::geometry_state(base, kept, "joint-bank-neighbor-workspace");
  Work work(base, seconds, c.repair_contract ? c.repair_contract->board_sha256 : std::string());
  work.initialize();
  Terminal terminal;
  terminal.pad = target;
  work.generate(terminal);
  if (terminal.choices.empty())
    work.local_refine(terminal);
  auto &e = work.evaluator;
  e.accesses.resize(d->pads()->size());
  const auto allowed =
      d->nets()->Get(uint32_t(net))->allowed_layers() & e.signal_layers;
  const auto source = c.pad(root);
  const auto source_layers = d->pads()->Get(root)->copper_layers() & allowed;
  std::set<std::tuple<int64_t, int64_t, uint32_t>> goal_keys;
  auto goal = [&](pcbdc_point at, uint32_t layers) {
    if (!package::inside(plan.region, at))
      return;
    for (uint32_t layer = 0; layer < d->layers()->size(); ++layer)
      if (layers & allowed & (uint32_t(1) << layer))
        if (at.x != source.x || at.y != source.y ||
            !(source_layers & (uint32_t(1) << layer)))
          goal_keys.insert({at.x, at.y, layer});
  };
  for (auto m : removed_metal) {
    for (auto other : kept)
      if (other.net == net && copper_contact(m, other)) {
        const double dx = other.x2 - other.x1, dy = other.y2 - other.y1,
                     den = dx * dx + dy * dy;
        double best = std::numeric_limits<double>::infinity();
        pcbdc_point point{};
        for (auto at : {pcbdc_point{m.x1, m.y1}, pcbdc_point{m.x2, m.y2}}) {
          const auto t =
              den ? std::clamp(
                        ((at.x - other.x1) * dx + (at.y - other.y1) * dy) / den,
                        0.0, 1.0)
                  : 0.0;
          pcbdc_point projected{std::llround(other.x1 + t * dx),
                             std::llround(other.y1 + t * dy)};
          const auto distance = std::hypot(double(at.x - projected.x),
                                           double(at.y - projected.y));
          if (distance < best) {
            best = distance;
            point = projected;
          }
        }
        goal(point, m.layers & other.layers);
      }
    for (uint32_t pad = 0; pad < d->pads()->size(); ++pad)
      if (pad != root && d->pads()->Get(pad)->net() == net &&
          copper_pad_contact(c, pad, m))
        goal(c.pad(pad), m.layers & d->pads()->Get(pad)->copper_layers());
  }
  require(!goal_keys.empty(), "Joint bank path has no retained boundary goals");
  std::stable_sort(
      terminal.choices.begin(), terminal.choices.end(),
      [](const auto &a, const auto &b) { return a.cost < b.cost; });
  work.terminals.push_back(
      terminal); // every choice offered or refused stays in the report
  std::vector<size_t> neighbor_ids;
  for (auto pad : neighbors) {
    Terminal adjacent;
    adjacent.pad = pad;
    work.generate(adjacent);
    if (adjacent.choices.empty())
      work.local_refine(adjacent);
    std::stable_sort(
        adjacent.choices.begin(), adjacent.choices.end(),
        [](const auto &a, const auto &b) { return a.cost < b.cost; });
    neighbor_ids.push_back(work.terminals.size());
    work.terminals.push_back(std::move(adjacent));
  }
  std::stable_sort(neighbor_ids.begin(), neighbor_ids.end(),
                   [&](auto a, auto b) {
                     return work.terminals[a].choices.size() <
                            work.terminals[b].choices.size();
                   });
  const auto baseline_count = e.state->copper.size();
  const auto baseline_index = e.state->index;
  std::ostringstream attempts;
  attempts << '[';
  size_t tried = 0;
  for (const auto &choice : terminal.choices) {
    deadline.check();
    e.budget();
    e.state->copper.resize(baseline_count);
    e.state->index = baseline_index;
    const auto initial_expansions = e.state->expansions;
    bool routed =
        work.commit(choice, d->pads()->Get(target)->net(), true, target);
    work.selected.assign(work.terminals.size(), -1);
    work.best = work.selected;
    work.best_count = 0;
    if (routed && !neighbor_ids.empty())
      routed = work.solve(neighbor_ids, 0, 0, false);
    std::vector<std::pair<uint32_t, const Choice *>> reserved{
        {target, &choice}};
    if (routed)
      for (auto i : neighbor_ids) {
        require(work.selected[i] >= 0,
                "Missing regenerated neighbor selection");
        reserved.push_back(
            {work.terminals[i].pad,
             &work.terminals[i].choices[size_t(work.selected[i])]});
      }
    const auto access_end = e.state->copper.size();
    std::optional<Goal> failed_goal;
    size_t goals_connected = 0;
    if (routed)
      for (auto [x, y, layer] : goal_keys) {
        std::vector<Goal> goals{{{x, y}, layer}};
        bool found = e.patterns(source, source_layers, goals, net);
        for (int64_t grid : {100'000, 50'000}) {
          if (found)
            break;
          e.options.grid_nm = grid;
          found = e.maze(source, source_layers, goals, allowed, net, root, -1,
                         UINT64_MAX, &plan.region);
        }
        if (!found) {
          failed_goal = goals.front();
          routed = false;
          break;
        }
        ++goals_connected;
      }
    std::string rejection;
    if (routed) {
      try {
        // Routes to several contacts can share the same first piece. Existing records are
        // kept as they are and each new piece is added once, so that one piece of copper
        // has one record and one owner.
        auto metal = kept;
        auto present = physical_keys(kept);
        for (size_t i = baseline_count; i < e.state->copper.size(); ++i)
          if (present.insert(copper_key(e.state->copper[i])).second)
            metal.push_back(e.state->copper[i]);
        auto state =
            package::geometry_state(c, metal, "joint-bank-access-replacement");
        auto before = source_graph, after = package::graph(c, *state, deadline);
        package::preserve(c, *before, *state, *after);
        package::bind_graph(c, *state, after);
        Candidate staged = c;
        staged.routing = state;
        auto packages = std::make_shared<PackageStore>(*c.packages);
        auto &changed = package::find(*packages, id);
        std::erase_if(changed.owned,
                      [&](auto m) { return removed.contains(copper_key(m)); });
        auto owned_keys = package::keys(changed.owned);
        const auto kept_keys = physical_keys(std::vector<pcbdc_copper>(
            e.state->copper.begin(), e.state->copper.begin() + access_end));
        for (size_t i = access_end; i < e.state->copper.size(); ++i) {
          auto m = e.state->copper[i];
          if (!kept_keys.contains(copper_key(m)) &&
              owned_keys.insert(copper_key(m)).second)
            changed.owned.push_back(m);
        }
        package::verify_contacts(staged, plan, changed.owned, *state, *after);
        ++changed.generation;
        require(changed.generation, "Package generation overflow");
        package::invalidate_proposals(*packages, id);
        staged.packages = packages;
        changed.contacts = package::contacts(staged, changed, deadline);
        changed.dependency = package::dependency(staged, changed);
        Hash lineage;
        package::text_hash(lineage, changed.lineage);
        package::text_hash(lineage, c.digest());
        package::vector_hash(lineage, changed.owned);
        changed.lineage = lineage.finish();
        auto access = std::make_shared<PackageAccessState>(*c.access);
        std::erase_if(access->owned, [&](const auto &owned) {
          return neighbors.contains(owned.first);
        });
        auto existing = physical_keys(kept);
        for (auto [pad, selected] : reserved) {
          auto w =
              std::find_if(access->witnesses.begin(), access->witnesses.end(),
                           [&](auto &v) { return v.pad == pad; });
          require(w != access->witnesses.end() &&
                      (pad != target || w->kind != "realized-channel"),
                  "Joint bank target already has a reserved channel");
          w->kind = selected->plane >= 0 ? "retained-plane-boundary" : "realized-channel";
          w->target = none;
          w->plane = selected->plane;
          w->channel.reset();
          if (selected->plane < 0)
            w->channel = selected->channel;
          const auto ti =
              std::find_if(work.terminals.begin(), work.terminals.end(),
                           [&](auto &v) { return v.pad == pad; });
          w->alternatives = uint32_t(ti->choices.size());
          w->path = {{pad, {}}};
          for (auto m : selected->copper) {
            w->path.push_back({none, m});
            if (existing.insert(copper_key(m)).second)
              access->owned.push_back({pad, m});
          }
        }
        access->source_physical = c.digest();
        access->source_board = c.repair_contract->board_sha256;
        staged.access = access;
        staged.global_plan.reset();
        staged.channel_resources.reset();
        package::bind_authority(staged, *state);
        access_routing_change(staged);
        package::validate_store(staged, *packages);
        deadline.check();
        e.budget();
        attempts << ']';
        std::ostringstream result;
        result << "{\"geometry_committed\":true,\"requires_independent_check\":"
                  "true,\"source_physical_digest\":\""
               << c.digest() << "\",\"plan_id\":" << id
               << ",\"root_pad\":" << root << ",\"target_pad\":" << target
               << ",\"offered_choices\":" << terminal.choices.size()
               << ",\"selected_choice\":" << tried
               << ",\"regenerated_neighbors\":" << neighbors.size()
               << ",\"neighbor_assignment_policy\":\"first-compatible-joint-"
                  "assignment-per-target-choice\",\"boundary_goals\":"
               << goal_keys.size()
               << ",\"access_enumeration\":" << work.report()
               << ",\"prior_attempts\":" << attempts.str()
               << ",\"selected_copper\":[";
        for (size_t i = baseline_count; i < state->copper.size(); ++i) {
          if (i > baseline_count)
            result << ',';
          package::write_metal(result, state->copper[i]);
        }
        result << "],\"state\":" << access_report(staged) << '}';
        auto reply = result.str();
        c = std::move(staged);
        return reply;
      } catch (const std::runtime_error &error) {
        rejection = error.what();
      }
    } else
      rejection = "no-exact-boundary-route-with-reserved-access";
    if (tried++)
      attempts << ',';
    attempts << "{\"choice\":" << tried - 1
             << ",\"expansions\":" << e.state->expansions - initial_expansions
             << ",\"reason\":";
    package::write_text(attempts, rejection);
    attempts << ",\"goals_connected\":" << goals_connected;
    if (failed_goal)
      attempts << ",\"failed_goal\":{\"x\":" << failed_goal->point.x
               << ",\"y\":" << failed_goal->point.y
               << ",\"layer\":" << failed_goal->layer << '}';
    attempts << '}';
  }
  attempts << ']';
  return std::string("{\"geometry_committed\":false,\"status\":\"") +
         (work.search_exhausted ? "joint-access-node-budget-exhausted"
                                : "target-choices-exhausted-under-first-"
                                  "compatible-neighbor-policy") +
         "\",\"offered_choices\":" + std::to_string(terminal.choices.size()) +
         ",\"access_enumeration\":" + work.report() +
         ",\"attempts\":" + attempts.str() + ",\"state\":" + access_report(c) +
         "}";
}

} // namespace package_access

// ---- Part 6: functions declared in engine.hpp ----
std::string access_identity(const Candidate &c) {
  return c.access ? package_access::identity(*c.access) : std::string{};
}
void access_validate(const Candidate &c) {
  if (c.access)
    package_access::validate(c, *c.access);
}
void access_routing_change(Candidate &c) {
  if (c.access && c.access->poses != c.pose_digest()) {
    auto changed = std::make_shared<PackageAccessState>(*c.access);
    changed->active = false;
    std::set<CopperKey> present;
    for (auto m : c.routing->copper)
      present.insert(copper_key(m));
    std::erase_if(changed->owned, [&](const auto &owned) {
      auto [pad, m] = owned;
      if (present.contains(copper_key(m)))
        return false;
      bool affected = false;
      auto area = package::bounds(m, c.db->design->rules()->clearance_nm());
      if (c.dirty)
        for (const auto &r : c.dirty->regions)
          affected |=
              r.component == c.db->design->pads()->Get(pad)->component() ||
              r.before.meets(area) || r.after.meets(area);
      require(affected, "Routing would discard distant owned access copper; "
                        "rebuild joint access first");
      return true;
    });
    c.access = changed;
  }
  // A witness through existing copper depends on that copper but does not own it. When
  // later routing or a package change alters it, the path is looked up again in the new
  // copper; the escapes laid by realize() stay as they are.
  if (c.access && c.access->active) {
    auto refreshed = std::make_shared<PackageAccessState>(*c.access);
    package_access::RetainedPaths paths(c);
    paths.initialize();
    for (auto &w : refreshed->witnesses)
      if (w.kind != "realized-channel" &&
          std::none_of(refreshed->owned.begin(), refreshed->owned.end(),
                       [&](const auto &owned) { return owned.first == w.pad; })) {
        package_access::Terminal terminal;
        terminal.pad = w.pad;
        if (!paths.retained(terminal)) {
          // When later routing (coupled repair, rip-up) has removed the copper such a
          // witness ran through, the pad simply goes back to "uncovered". Whether nets are
          // connected is decided by the contact audit and the external check, not here.
          w.kind = "uncovered";
          w.path.clear();
          w.target = none;
          w.plane = -1;
          w.channel.reset();
          w.alternatives = 0;
          continue;
        }
        w.kind = terminal.kind;
        w.target = terminal.target;
        w.plane = terminal.plane;
        w.path.clear();
        for (auto vertex : terminal.path) {
          if (vertex < c.db->design->pads()->size())
            w.path.push_back({vertex, {}});
          else
            w.path.push_back(
                {none,
                 c.routing->copper[vertex - c.db->design->pads()->size()]});
        }
      }
    c.access = refreshed;
  }
  access_validate(c);
}
flatbuffers::Offset<ir::AccessStore>
save_access(flatbuffers::FlatBufferBuilder &b, const Candidate &c) {
  if (!c.access)
    return {};
  access_validate(c);
  const auto &s = *c.access;
  std::vector<flatbuffers::Offset<ir::AccessWitness>> witnesses;
  for (const auto &w : s.witnesses) {
    std::vector<flatbuffers::Offset<ir::AccessObject>> path;
    for (const auto &p : w.path)
      path.push_back(
          ir::CreateAccessObject(b, p.pad,
                                 p.copper ? package::save_metal(b, *p.copper)
                                          : flatbuffers::Offset<ir::Copper>{}));
    auto objects = b.CreateVector(path);
    auto kind = b.CreateString(w.kind);
    auto channel = w.channel ? package::save_metal(b, *w.channel)
                             : flatbuffers::Offset<ir::Copper>{};
    witnesses.push_back(ir::CreateAccessWitness(
        b, w.pad, kind, w.target, w.plane, objects, channel, w.alternatives));
  }
  std::vector<flatbuffers::Offset<ir::AccessOwned>> owned;
  for (auto [pad, m] : s.owned)
    owned.push_back(ir::CreateAccessOwned(b, pad, package::save_metal(b, m)));
  auto source = b.CreateString(s.source_physical),
       board = b.CreateString(s.source_board), poses = b.CreateString(s.poses),
       digest = b.CreateString(package_access::identity(s));
  auto wv = b.CreateVector(witnesses);
  auto ov = b.CreateVector(owned);
  return ir::CreateAccessStore(b, package_access::required_version(s), source,
                               board, poses, wv, ov, digest,
                               s.active);
}
void restore_access(Candidate &c, const ir::AccessStore *raw) {
  if (!raw)
    return;
  require(raw->version() == 1 || raw->version() == 2,
          "Unsupported access snapshot version");
  require(raw->witnesses()->size() <= c.db->design->pads()->size() &&
              raw->owned()->size() <= 10'000,
          "Access snapshot size budget exceeded");
  auto s = std::make_shared<PackageAccessState>();
  s->source_physical = package::read_text(raw->source_physical());
  s->source_board = package::read_text(raw->source_board());
  s->poses = package::read_text(raw->pose_digest());
  s->active = raw->active();
  size_t budget = 0;
  for (auto rw : *raw->witnesses()) {
    AccessWitness w;
    w.pad = rw->pad();
    w.target = rw->target_pad();
    w.plane = rw->plane();
    w.kind = package::read_text(rw->kind(), 63);
    w.alternatives = rw->alternatives();
    require(rw->path()->size() <= 262'144 - budget,
            "Access path budget exceeded");
    budget += rw->path()->size();
    for (auto rp : *rw->path()) {
      AccessPathObject p;
      p.pad = rp->pad();
      if (rp->copper())
        p.copper = package::read_metal(rp->copper(), budget);
      w.path.push_back(p);
    }
    if (rw->channel())
      w.channel = package::read_metal(rw->channel(), budget);
    s->witnesses.push_back(std::move(w));
  }
  for (auto p : *raw->owned())
    s->owned.push_back({p->pad(), package::read_metal(p->copper(), budget)});
  package_access::validate(c, *s);
  require(raw->version() == package_access::required_version(*s),
          "Access snapshot capability/version mismatch");
  require(package_access::identity(*s) == package::read_text(raw->digest()),
          "Access snapshot digest mismatch");
  c.access = s;
}
std::string access_report(const Candidate &c) {
  if (!c.access)
    return "{\"status\":\"not-planned\"}";
  const auto &s = *c.access;
  size_t uncovered = 0, channel = 0, plane = 0, retained = 0;
  for (const auto &w : s.witnesses) {
    uncovered += w.kind == "uncovered";
    channel += w.kind == "realized-channel";
    plane += w.kind == "retained-plane-boundary";
    retained += w.kind == "retained-terminal-tree";
  }
  std::ostringstream out;
  out << "{\"version\":" << package_access::required_version(s)
      << ",\"active\":" << (s.active ? "true" : "false")
      << ",\"pose_current\":" << (s.poses == c.pose_digest() ? "true" : "false")
      << ",\"digest\":\"" << package_access::identity(s)
      << "\",\"required_terminals\":" << s.witnesses.size()
      << ",\"retained_terminal_witnesses\":" << retained
      << ",\"retained_plane_boundaries\":" << plane
      << ",\"realized_channels\":" << channel << ",\"uncovered\":" << uncovered
      << ",\"owned_objects\":" << s.owned.size()
      << ",\"gate_c_pass\":false,\"requires_independent_check\":true}";
  return out.str();
}
std::vector<std::vector<RoutePoint>> existing_access_ports(
    const Candidate &c, uint32_t pad, uint32_t layer) {
  std::vector<std::vector<RoutePoint>> result;
  if (!c.access || !c.access->active ||
      c.access->poses != c.pose_digest() || !c.routing)
    return result;
  const auto found = std::lower_bound(c.access->witnesses.begin(),
      c.access->witnesses.end(), pad,
      [](const auto &w, uint32_t id) { return w.pad < id; });
  if (found == c.access->witnesses.end() || found->pad != pad ||
      found->kind == "uncovered")
    return result;
  auto net = c.db->design->pads()->Get(pad)->net();
  const auto mask = uint32_t(1) << layer;
  bool allowed = net >= 0 &&
      (c.db->design->nets()->Get(uint32_t(net))->allowed_layers() & mask);
  if (found->plane >= 0)
    allowed |= c.db->design->planes()->Get(uint32_t(found->plane))->layer() == layer;
  if (!allowed)
    return result;
  std::set<std::pair<int64_t, int64_t>> seen;
  auto add = [&](pcbdc_point p) {
    if (seen.insert({p.x, p.y}).second)
      result.push_back({{p, layer}});
  };
  if (found->channel && (found->channel->layers & mask))
    add({found->channel->x2, found->channel->y2});
  for (const auto &node : found->path)
    if (node.copper && node.copper->drill_nm &&
        (node.copper->layers & mask))
      add({node.copper->x1, node.copper->y1});
  return result;
}
std::vector<pcbdc_copper> protected_access_copper(const Candidate &c) {
  std::vector<pcbdc_copper> result;
  if (c.access && c.access->active && c.access->poses == c.pose_digest())
    for (auto [pad, m] : c.access->owned) {
      (void)pad;
      result.push_back(m);
    }
  return result;
}
