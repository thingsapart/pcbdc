// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// Package ownership: which copper at the pins of a package may be replaced, and replacing it.
//
// Not a standalone header. router.cpp includes it first of its six late includes, inside
// namespace pcbdc::native: it uses Evaluator, RouteState, Connectivity, audit_connectivity,
// CopperKey and the repair-contract functions defined above it there.
//
// The router's copper has no owner: nothing may remove a piece without knowing what depends on
// it. A PackagePlan claims, for the pads of some components, the first stretch of track leaving
// each pad, after proving from the contact graph where that stretch ends and what it joins
// (its boundary contacts). Owned copper may then be replaced by a generated alternative in one
// transaction: build the new copper, test it exactly, audit it, require every pad group and
// boundary contact to survive, and only then swap the candidate's state. All operations need
// current copper and a repair contract recorded for exactly this state (package::current).
//
// Parts, in order:
//   1. Data: PackageContact, PackageMigration, PackageAlternative, PackagePlan,
//      PackageProposal, PackageStore
//   2. namespace package, helpers: limits, Deadline and bounded, hashing and JSON of copper,
//      ownership, influence, dependency (what a plan's validity depends on), current
//   3. Trial states: geometry_state, graph, preserve, bind_graph, bind_authority, remaining
//   4. Boundary: contacts, verify_contacts
//   5. Operations: materialize, trial, find, capture, alternatives, prepare, apply
//   6. Validation of a whole store: store_digest, validate_metal, validate_store
//   7. Hooks for the router: package_routing_change, package_routing_identity
//   8. Saving and restoring: save_packages, restore_packages
//   9. package_report (JSON)
// ---- Part 1: data ----
struct PackageContact {
  uint32_t pad = none, terminal = none, layers = 0;
  int32_t net = -1;
  std::optional<pcbdc_copper> copper;
  bool usable = false;
};
struct PackageMigration {
  uint32_t pad;
  pcbdc_copper original, prefix;
  std::optional<pcbdc_copper> remainder;
  std::optional<pcbdc_copper> support{};
  std::vector<pcbdc_copper> rooted_path{};
};
struct PackageAlternative {
  std::string label;
  pcbdc_copper remove;
  std::vector<pcbdc_copper> add;
  std::vector<pcbdc_copper> remove_more{};
};
struct PackagePlan {
  uint64_t id = 0;
  std::vector<uint32_t> components, terminals;
  std::vector<pcbdc_copper> base_owned, owned;
  std::vector<PackageContact> contacts;
  std::vector<PackageMigration> migrations;
  Bounds region;
  std::string source_physical, source_board, dependency, lineage;
  uint32_t generation = 0;
  bool active = true;
  std::string invalidation_reason;
  std::vector<PackageAlternative> alternatives;
  std::vector<uint32_t> template_targets;
  bool escape_capture = false;
};
struct PackageProposal {
  std::string token, source_physical, certificate, dependency, ownership,
      precheck;
  uint64_t plan_id = 0;
  uint32_t alternative = 0;
};
struct PackageStore {
  uint16_t version = 1;
  uint64_t next_id = 1;
  std::vector<PackagePlan> plans;
  std::vector<PackageProposal> proposals;
};
// ---- Part 2: helpers ----
namespace package {
constexpr size_t max_plans = 1024, max_owned = 512, max_alternatives = 64,
                 max_contacts = 4096, max_proposals = 4096;
struct Deadline {
  struct Exhausted {};
  std::chrono::steady_clock::time_point end;
  explicit Deadline(double seconds) {
    require(std::isfinite(seconds) && seconds > 0 && seconds <= 30,
            "Invalid package transaction budget");
    end = std::chrono::steady_clock::now() +
          std::chrono::duration_cast<std::chrono::steady_clock::duration>(
              std::chrono::duration<double>(seconds));
  }
  double remaining() const {
    const auto seconds =
        std::chrono::duration<double>(end - std::chrono::steady_clock::now())
            .count();
    if (seconds <= 0)
      throw Exhausted{};
    return seconds;
  }
  void check() const { (void)remaining(); }
};
template <class Function> auto bounded(double seconds, Function function) {
  Deadline deadline(seconds);
  try {
    return function(deadline);
  } catch (const Deadline::Exhausted &) {
    throw std::runtime_error(
        "Package operation budget exhausted; transaction rolled back");
  }
}
inline void text_hash(Hash &h, const std::string &s) {
  h.integer(s.size());
  h.add(s.data(), s.size());
}
inline void metal_hash(Hash &h, pcbdc_copper c) {
  std::apply([&](auto... v) { (h.integer(uint64_t(v)), ...); }, copper_key(c));
}
inline std::string metal_id(pcbdc_copper c) {
  Hash h;
  metal_hash(h, c);
  return h.finish();
}
inline void write_metal(std::ostream &o, const pcbdc_copper &c) {
  o << "{\"x1\":" << c.x1 << ",\"y1\":" << c.y1 << ",\"x2\":" << c.x2
    << ",\"y2\":" << c.y2 << ",\"width_nm\":" << c.width_nm
    << ",\"drill_nm\":" << c.drill_nm << ",\"net\":" << c.net
    << ",\"layers\":" << c.layers << '}';
}
inline bool inside(const Bounds &b, pcbdc_point p) {
  return p.x >= b.x1 && p.x <= b.x2 && p.y >= b.y1 && p.y <= b.y2;
}
inline Bounds bounds(pcbdc_copper c, int64_t extra = 0) {
  const auto r = (c.width_nm + 1) / 2 + extra + 2;
  return {std::min(c.x1, c.x2) - r, std::min(c.y1, c.y2) - r,
          std::max(c.x1, c.x2) + r, std::max(c.y1, c.y2) + r};
}
inline bool has(const std::vector<uint32_t> &ids, uint32_t i) {
  return std::binary_search(ids.begin(), ids.end(), i);
}
inline std::set<CopperKey> keys(const std::vector<pcbdc_copper> &copper) {
  std::set<CopperKey> result;
  for (auto c : copper)
    require(result.insert(copper_key(c)).second,
            "Duplicate package-owned copper");
  return result;
}
inline std::string ownership(const PackagePlan &p) {
  Hash h;
  h.integer(p.id);
  h.integer(p.generation);
  for (auto k : keys(p.owned))
    std::apply([&](auto... v) { (h.integer(uint64_t(v)), ...); }, k);
  text_hash(h, p.lineage);
  return h.finish();
}
inline bool owned_present(const Candidate &c, const PackagePlan &p) {
  if (!c.routing)
    return false;
  std::map<CopperKey, size_t> counts;
  for (auto m : c.routing->copper)
    ++counts[copper_key(m)];
  for (auto m : p.owned)
    if (counts[copper_key(m)] != 1)
      return false;
  return true;
}
inline Bounds influence(const Candidate &c, const PackagePlan &p) {
  auto r = c.db->design->rules();
  int64_t gap = std::max({r->clearance_nm(), r->same_net_pad_clearance_nm(),
                          r->hole_clearance_nm(), r->pad_hole_clearance_nm()});
  for (auto n : *c.db->design->nets())
    gap = std::max(gap, n->clearance_nm());
  int64_t diameter = r->via_diameter_nm();
  for (auto m : p.owned)
    diameter = std::max(diameter, m.width_nm);
  for (auto m : p.base_owned)
    diameter = std::max(diameter, m.width_nm);
  auto halo = gap + (diameter + 1) / 2 + 2;
  return {std::max(-coordinate_limit, p.region.x1 - halo),
          std::max(-coordinate_limit, p.region.y1 - halo),
          std::min(coordinate_limit, p.region.x2 + halo),
          std::min(coordinate_limit, p.region.y2 + halo)};
}
inline std::string dependency(const Candidate &c, const PackagePlan &p) {
  Hash h;
  if (!p.template_targets.empty()) {
    text_hash(h, "targeted-package-templates-v2");
    h.integer(p.template_targets.size());
    for (auto id : p.template_targets)
      h.integer(id);
  }
  if (p.escape_capture)
    text_hash(h, "checked-attached-via-capture-v3");
  const auto area = influence(c, p);
  text_hash(h, c.db->digest);
  text_hash(h, PCBDC_BUILD_FINGERPRINT);
  for (auto i : p.components) {
    auto at = c.pose(i);
    h.integer(i);
    h.integer(at.x);
    h.integer(at.y);
    h.integer(at.angle_udeg);
    h.integer(at.bottom);
  }
  for (size_t page = 0; page < c.pages.size(); ++page) {
    auto spatial = c.spatial(page);
    for (const auto &entry : spatial->entries)
      if (entry.bounds.meets(area)) {
        const auto &pad = spatial->prepared[entry.pad - spatial->first_pad];
        h.integer(entry.pad);
        h.integer(entry.bounds.x1);
        h.integer(entry.bounds.y1);
        h.integer(entry.bounds.x2);
        h.integer(entry.bounds.y2);
        auto at = c.pose(c.db->design->pads()->Get(entry.pad)->component());
        h.integer(at.x);
        h.integer(at.y);
        h.integer(at.angle_udeg);
        h.integer(at.bottom);
        h.integer(pad.layers); // a drilled pad is an obstacle on every layer
      }
  }
  auto own = keys(p.owned);
  if (c.routing) {
    std::vector<CopperKey> local;
    for (auto m : c.routing->copper)
      if (!own.contains(copper_key(m)) &&
          bounds(m, c.db->design->rules()->clearance_nm()).meets(area))
        local.push_back(copper_key(m));
    std::sort(local.begin(), local.end());
    h.integer(local.size());
    for (auto key : local)
      std::apply([&](auto... v) { (h.integer(uint64_t(v)), ...); }, key);
  }
  uint32_t index = 0;
  for (auto ex : *c.db->design->exclusions()) {
    auto at = ex->anchor() < 0 ? pcbdc_pose{} : c.pose(uint32_t(ex->anchor()));
    auto polygon = geo::loop(ex->polygon(), ex->anchor() < 0 ? nullptr : &at);
    Bounds box;
    for (auto v : polygon)
      box.merge({int64_t(std::floor(v.x)), int64_t(std::floor(v.y)),
                 int64_t(std::ceil(v.x)), int64_t(std::ceil(v.y))});
    if (box.meets(area)) {
      h.integer(index);
      h.integer(at.x);
      h.integer(at.y);
      h.integer(at.angle_udeg);
      h.integer(at.bottom);
    }
    ++index;
  }
  return h.finish();
}
inline void current(const Candidate &c) {
  require(c.routing && c.routing->pose_digest == c.pose_digest() &&
              c.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT,
          "Package transaction requires current exact copper");
  require(c.repair_contract &&
              c.repair_contract->source_physical_digest == c.digest(),
          "Package transaction requires fresh checked source connectivity");
  validate_repair_contract(c, *c.repair_contract);
}
// ---- Part 3: trial states ----
// geometry_state() builds a RouteState from a list of copper; graph() audits it; preserve()
// requires that every pad group connected before is still connected.
inline std::shared_ptr<RouteState>
geometry_state(const Candidate &c, const std::vector<pcbdc_copper> &metal,
               const char *reason) {
  auto state = std::make_shared<RouteState>(*c.routing);
  state->copper = metal;
  state->index = CopperGrid(*c.db);
  state->connectivity.reset();
  for (uint32_t i = 0; i < metal.size(); ++i)
    state->index.insert(metal[i], i);
  state->flags |= PCBDC_ROUTE_RETAINED_SEED;
  state->guide_key.clear();
  state->reuse_reason = reason;
  state->termination = "completed-package-transaction";
  state->detail_report = "{\"package_transaction\":true,\"zone_fill_verified\":"
                         "false,\"requires_independent_check\":true,\"routing_"
                         "counters_inherited\":true,"
                         "\"timing_scope\":\"Package call timed separately "
                         "from inherited seed routing context\"}";
  Hash h;
  text_hash(h, c.routing->evaluation_key);
  text_hash(h, reason);
  for (auto m : metal)
    metal_hash(h, m);
  state->evaluation_key = h.finish();
  return state;
}
inline std::shared_ptr<Connectivity>
graph(const Candidate &c, const RouteState &s, Deadline &deadline) {
  deadline.check();
  auto g = audit_connectivity(c, s, false);
  deadline.check();
  require(g->verified, "Package contact audit incomplete");
  return g;
}
inline void preserve(const Candidate &c, const Connectivity &before,
                     const RouteState &state, const Connectivity &after) {
  for (const auto &[net, pads] : before.groups) {
    (void)net;
    for (auto p : pads)
      require(after.components[p] == after.components[pads.front()],
              "Package replacement splits a native terminal group");
  }
  require(
      c.repair_contract &&
          repair_contract_preserved(c, *c.repair_contract, state, after),
      "Package replacement breaks checked groups or protected plane anchors");
}
inline void bind_graph(const Candidate &c, RouteState &state,
                       std::shared_ptr<const Connectivity> g) {
  state.connectivity = std::move(g);
  for (const auto &[net, pads] : state.connectivity->groups) {
    auto root = state.roots[net];
    if (root == none)
      root = state.roots[net] = pads.front();
    for (auto p : pads)
      state.connected[p] = state.connectivity->components[p] ==
                           state.connectivity->components[root];
  }
  (void)c;
}
inline void bind_authority(Candidate &staged, RouteState &state) {
  Hash h;
  text_hash(h, state.evaluation_key);
  text_hash(h, package_routing_identity(staged));
  state.evaluation_key = h.finish();
}
inline std::vector<pcbdc_copper> remaining(const Candidate &c,
                                        const PackagePlan &p) {
  require(owned_present(c, p),
          "Package ownership no longer matches exact unique copper");
  const auto own = keys(p.owned);
  std::vector<pcbdc_copper> result;
  for (auto m : c.routing->copper)
    if (!own.contains(copper_key(m)))
      result.push_back(m);
  return result;
}
// ---- Part 4: boundary ----
// contacts() finds, from the full contact graph, every place where a plan's owned copper
// touches something it does not own: pads, and copper that continues beyond the plan.
inline std::vector<PackageContact>
contacts(const Candidate &c, const PackagePlan &p, Deadline &deadline) {
  auto full = graph(c, *c.routing, deadline);
  auto outside = geometry_state(c, remaining(c, p), "package-boundary-audit");
  auto external = graph(c, *outside, deadline);
  const auto np = c.db->design->pads()->size();
  std::set<uint32_t> rooted;
  for (uint32_t i = 0; i < np; ++i)
    if (c.db->design->pads()->Get(i)->net() >= 0 &&
        !has(p.components, c.db->design->pads()->Get(i)->component()))
      rooted.insert(external->components[i]);
  std::vector<PackageContact> result;
  std::set<std::pair<uint32_t, CopperKey>> seen;
  std::set<std::pair<uint32_t, uint32_t>> seen_pads;
  std::set<uint32_t> usable_components;
  for (auto own : p.owned) {
    deadline.check();
    size_t oi = 0;
    while (oi < c.routing->copper.size() &&
           copper_key(c.routing->copper[oi]) != copper_key(own))
      ++oi;
    require(oi < c.routing->copper.size(), "Missing owned contact object");
    auto component = full->components[np + oi];
    uint32_t witness = none;
    for (auto pad : p.terminals)
      if (full->components[pad] == component) {
        witness = pad;
        break;
      }
    require(witness != none,
            "Package-owned copper is not rooted in its terminal scope");
    for (uint32_t pad = 0; pad < np; ++pad)
      if (!has(p.components, c.db->design->pads()->Get(pad)->component()) &&
          copper_pad_contact(c, pad, own) &&
          seen_pads.insert({witness, pad}).second) {
        bool usable = rooted.contains(external->components[pad]);
        result.push_back(
            {pad,
             witness,
             own.layers & c.db->design->pads()->Get(pad)->copper_layers(),
             own.net,
             {},
             usable});
        if (usable)
          usable_components.insert(component);
      }
    for (size_t i = 0; i < outside->copper.size(); ++i) {
      auto other = outside->copper[i];
      if (copper_contact(own, other) &&
          seen.insert({witness, copper_key(other)}).second) {
        bool usable = rooted.contains(external->components[np + i]);
        result.push_back(
            {none, witness, own.layers & other.layers, own.net, other, usable});
        if (usable)
          usable_components.insert(component);
      }
    }
    require(result.size() <= max_contacts,
            "Package boundary contact budget exceeded");
  }
  for (auto own : p.owned) {
    size_t i = 0;
    while (i < c.routing->copper.size() &&
           copper_key(c.routing->copper[i]) != copper_key(own))
      ++i;
    require(usable_components.contains(full->components[np + i]),
            "Package fragment has no rooted external boundary");
  }
  return result;
}
inline void verify_contacts(const Candidate &c, const PackagePlan &p,
                            const std::vector<pcbdc_copper> &owned,
                            const RouteState &state, const Connectivity &g) {
  const auto np = c.db->design->pads()->size();
  for (const auto &contact : p.contacts) {
    bool found = false;
    for (auto metal : owned) {
      auto it =
          std::find_if(state.copper.begin(), state.copper.end(), [&](auto m) {
            return copper_key(m) == copper_key(metal);
          });
      require(it != state.copper.end(), "Missing generated contact record");
      auto index = size_t(it - state.copper.begin());
      if (g.components[np + index] != g.components[contact.terminal])
        continue;
      if (contact.copper ? copper_contact(metal, *contact.copper)
                         : copper_pad_contact(c, contact.pad, metal)) {
        found = true;
        break;
      }
    }
    require(found,
            "Package replacement loses an exact external contact region");
  }
  for (auto metal : owned) {
    size_t i = 0;
    while (i < state.copper.size() &&
           copper_key(state.copper[i]) != copper_key(metal))
      ++i;
    require(i < state.copper.size(), "Missing generated ownership record");
    bool rooted = false;
    for (auto pad : p.terminals)
      rooted |= g.components[pad] == g.components[np + i];
    require(
        rooted,
        "Generated package fragment is disconnected from package terminals");
  }
}
// ---- Part 5: operations ----
// capture() creates a plan from existing copper; alternatives() generates replacement shapes
// for its owned copper; prepare() stores them as proposals with tokens; apply() carries out one
// proposal. materialize() and trial() build and test the copper of one alternative.
inline std::vector<pcbdc_copper> materialize(const PackagePlan &p,
                                          const PackageAlternative &a) {
  std::vector<pcbdc_copper> owned;
  bool removed = false;
  auto more = keys(a.remove_more);
  // Earlier accepted changes elsewhere in the plan stay; only the records named here are removed.
  for (auto m : p.owned)
    if (copper_key(m) == copper_key(a.remove))
      removed = true;
    else if (!more.contains(copper_key(m)))
      owned.push_back(m);
  require(removed, "Alternative does not belong to package base geometry");
  for (auto key : more)
    require(keys(p.owned).contains(key),
            "Alternative removes unowned auxiliary copper");
  owned.insert(owned.end(), a.add.begin(), a.add.end());
  require(owned.size() <= max_owned, "Package fragment budget exceeded");
  (void)keys(owned);
  return owned;
}
inline std::shared_ptr<RouteState> trial(const Candidate &c,
                                         const PackagePlan &p,
                                         const std::vector<pcbdc_copper> &owned,
                                         Deadline &deadline) {
  Candidate source = c;
  source.repair_contract.reset();
  source.global_plan.reset();
  auto kept = remaining(c, p);
  source.routing = geometry_state(c, kept, "package-private-workspace");
  Evaluator e(
      source,
      {100'000'000, 1'000'000'000, deadline.remaining(), 100'000, 0, 2'000'000, 0, 0, 0, 0, 0, 0},
      PCBDC_ROUTE_FRESH);
  e.state->copper = kept;
  e.state->index = source.routing->index;
  std::set<CopperKey> protected_keys;
  for (auto m : kept)
    protected_keys.insert(copper_key(m));
  try {
    for (auto m : owned) {
      deadline.check();
      require(inside(p.region, {m.x1, m.y1}) && inside(p.region, {m.x2, m.y2}),
              "Package alternative leaves its dependency region");
      require(!protected_keys.contains(copper_key(m)),
              "Package alternative would claim protected copper");
      auto n = c.db->design->nets()->Get(uint32_t(m.net));
      auto r = c.db->design->rules();
      require(m.drill_nm ? (m.layers == e.full_layers &&
                            m.width_nm >= r->via_diameter_nm() &&
                            m.drill_nm >= r->via_drill_nm())
                         : (m.width_nm >= n->width_nm() &&
                            (m.layers & n->allowed_layers()) == m.layers &&
                            (m.layers & e.signal_layers) == m.layers),
              "Package alternative violates width/layer/via rules");
      require(
          e.clear({m.x1, m.y1}, {m.x2, m.y2}, m.layers, m.width_nm, m.net,
                  m.drill_nm),
          "Package alternative has an exact copper/pad/drill/edge conflict");
      e.state->index.insert(m, uint32_t(e.state->copper.size()));
      e.state->copper.push_back(m);
    }
  } catch (const Stop &) {
    throw Deadline::Exhausted{};
  }
  auto result =
      geometry_state(c, e.state->copper, "native-package-replacement");
  auto after = graph(c, *result, deadline);
  auto before = graph(c, *c.routing, deadline);
  preserve(c, *before, *result, *after);
  verify_contacts(c, p, owned, *result, *after);
  bind_graph(c, *result, after);
  return result;
}
inline PackagePlan &find(PackageStore &s, uint64_t id) {
  auto it = std::find_if(s.plans.begin(), s.plans.end(),
                         [&](const auto &p) { return p.id == id; });
  require(it != s.plans.end(), "Unknown package plan");
  return *it;
}
inline const PackagePlan &find(const PackageStore &s, uint64_t id) {
  auto it = std::find_if(s.plans.begin(), s.plans.end(),
                         [&](const auto &p) { return p.id == id; });
  require(it != s.plans.end(), "Unknown package plan");
  return *it;
}
inline void invalidate_proposals(PackageStore &s, uint64_t id) {
  std::erase_if(s.proposals, [&](const auto &p) { return p.plan_id == id; });
}
inline std::string proposal_token(const PackageProposal &p) {
  Hash h;
  h.integer(p.plan_id);
  h.integer(p.alternative);
  text_hash(h, p.source_physical);
  text_hash(h, p.certificate);
  text_hash(h, p.dependency);
  text_hash(h, p.ownership);
  return h.finish();
}
inline uint64_t capture(Candidate &c, const uint32_t *components, size_t count,
                        Deadline &deadline,
                        const Candidate *checked_origin = nullptr) {
  current(checked_origin ? *checked_origin : c);
  if (checked_origin) {
    require(c.db == checked_origin->db &&
                c.pose_digest() == checked_origin->pose_digest() &&
                c.repair_contract &&
                c.repair_contract->digest ==
                    checked_origin->repair_contract->digest,
            "Invalid private canonical capture origin");
    std::set<CopperKey> before, after;
    for (auto m : checked_origin->routing->copper)
      before.insert(copper_key(m));
    for (auto m : c.routing->copper)
      after.insert(copper_key(m));
    require(before == after,
            "Canonical capture changes physical conductor geometry");
  }
  require(components && count && count <= 16,
          "Invalid package component scope");
  auto store = c.packages ? std::make_shared<PackageStore>(*c.packages)
                          : std::make_shared<PackageStore>();
  require(store->plans.size() < max_plans,
          "Package plan count budget exceeded");
  require(store->next_id < std::numeric_limits<uint64_t>::max(),
          "Package identifier budget exceeded");
  PackagePlan p;
  p.id = store->next_id++;
  p.components.assign(components, components + count);
  std::sort(p.components.begin(), p.components.end());
  require(std::adjacent_find(p.components.begin(), p.components.end()) ==
              p.components.end(),
          "Duplicate package component");
  for (auto ci : p.components) {
    require(ci < c.db->design->components()->size(),
            "Invalid package component");
    for (const auto &other : store->plans)
      if (other.active)
        require(!has(other.components, ci),
                "Component already has an active package owner");
    auto comp = c.db->design->components()->Get(ci);
    for (uint32_t pad = comp->first_pad();
         pad < comp->first_pad() + comp->pad_count(); ++pad) {
      auto raw = c.db->design->pads()->Get(pad);
      auto at = c.pad(pad);
      auto r = std::max(raw->size()->x(), raw->size()->y()) / 2 + 2'500'000;
      p.region.merge({at.x - r, at.y - r, at.x + r, at.y + r});
      if (raw->net() >= 0 && c.db->net_offsets[uint32_t(raw->net()) + 1] -
                                     c.db->net_offsets[uint32_t(raw->net())] >
                                 1)
        p.terminals.push_back(pad);
    }
  }
  std::sort(p.terminals.begin(), p.terminals.end());
  p.region.x1 = std::max(p.region.x1, -coordinate_limit);
  p.region.y1 = std::max(p.region.y1, -coordinate_limit);
  p.region.x2 = std::min(p.region.x2, coordinate_limit);
  p.region.y2 = std::min(p.region.y2, coordinate_limit);
  auto metal = c.routing->copper;
  auto planes = declared_plane_nets(*c.db);
  auto before = graph(c, *c.routing, deadline);
  std::set<CopperKey> already_owned;
  for (const auto &other : store->plans)
    if (other.active)
      for (auto m : other.owned)
        already_owned.insert(copper_key(m));
  std::map<CopperKey, size_t> multiplicity;
  for (auto m : metal)
    ++multiplicity[copper_key(m)];
  for (auto pad : p.terminals) {
    deadline.check();
    auto raw = c.db->design->pads()->Get(pad);
    auto net = uint32_t(raw->net());
    if (planes[net])
      continue;
    bool foreign = false;
    for (const auto &[n, pins] : before->groups)
      if (n == net && std::find(pins.begin(), pins.end(), pad) != pins.end())
        for (auto pin : pins)
          foreign |=
              !has(p.components, c.db->design->pads()->Get(pin)->component());
    if (!foreign)
      continue;
    auto at = c.pad(pad);
    for (size_t i = 0; i < metal.size(); ++i) {
      auto original = metal[i];
      const auto input_record = original;
      auto key = copper_key(original);
      if (original.net != int32_t(net) || original.drill_nm ||
          multiplicity[key] != 1 || already_owned.contains(key))
        continue;
      if (original.x1 != at.x || original.y1 != at.y) {
        if (original.x2 != at.x || original.y2 != at.y)
          continue;
        std::swap(original.x1, original.x2);
        std::swap(original.y1, original.y2);
      }
      auto dx = original.x2 - original.x1, dy = original.y2 - original.y1;
      auto steps = std::gcd(std::abs(dx), std::abs(dy));
      if (!steps)
        continue;
      const auto distance = std::hypot(double(dx), double(dy));
      auto k = std::min<int64_t>(
          steps, int64_t(std::floor(1'800'000.0 * steps / distance)));
      if (k <= 0)
        continue;
      pcbdc_copper prefix = original;
      prefix.x2 = at.x + dx / steps * k;
      prefix.y2 = at.y + dy / steps * k;
      if (!inside(p.region, {prefix.x2, prefix.y2}))
        continue;
      std::optional<pcbdc_copper> tail;
      if (k < steps) {
        tail = original;
        tail->x1 = prefix.x2;
        tail->y1 = prefix.y2;
      }
      // A track is split at a point on its own centreline with integer coordinates, so the
      // two pieces cover exactly the copper of the original, round ends included.
      metal[i] = prefix;
      if (tail)
        metal.push_back(*tail);
      p.owned.push_back(prefix);
      p.migrations.push_back({pad, input_record, prefix, tail});
      already_owned.insert(copper_key(prefix));
      break;
    }
    require(p.owned.size() <= max_owned,
            "Package migration fragment budget exceeded");
  }
  require(!p.owned.empty(), "No uniquely checked rooted package prefixes "
                            "available; existing copper stays protected");
  p.base_owned = p.owned;
  p.source_physical = checked_origin ? checked_origin->digest() : c.digest();
  p.source_board = c.repair_contract->board_sha256;
  auto state = geometry_state(c, metal, "checked-package-prefix-migration");
  auto after = graph(c, *state, deadline);
  preserve(c, *before, *state, *after);
  bind_graph(c, *state, after);
  Candidate staged = c;
  staged.routing = state;
  p.contacts = contacts(staged, p, deadline);
  p.dependency = dependency(staged, p);
  Hash lineage;
  text_hash(lineage, p.source_physical);
  text_hash(lineage, p.source_board);
  for (auto m : p.base_owned)
    metal_hash(lineage, m);
  p.lineage = lineage.finish();
  store->plans.push_back(p);
  staged.packages = store;
  bind_authority(staged, *state);
  staged.global_plan.reset();
  staged.channel_resources.reset();
  deadline.check();
  access_routing_change(staged);
  c = std::move(staged);
  return p.id;
}
inline std::vector<PackageAlternative> alternatives(const Candidate &c,
                                                    const PackagePlan &p) {
  std::vector<PackageAlternative> result;
  std::map<uint32_t, const PackageMigration *> leaves;
  for (const auto &m : p.migrations)
    if (m.rooted_path.size() > 1 && !m.prefix.drill_nm &&
        (!leaves.contains(m.pad) ||
         leaves[m.pad]->rooted_path.size() < m.rooted_path.size()))
      leaves[m.pad] = &m;
  for (auto [pad, leaf] : leaves) {
    if (!p.template_targets.empty() && !has(p.template_targets, pad))
      continue;
    const auto &path = leaf->rooted_path;
    if (std::any_of(path.begin(), path.end(), [&](auto m) {
          return m.drill_nm || m.layers != path.front().layers ||
                 m.width_nm != path.front().width_nm;
        }))
      continue;
    const auto first = path.front(), last = path.back();
    const pcbdc_point a{first.x1, first.y1}, b{last.x2, last.y2};
    auto emit = [&](std::string label, const std::vector<pcbdc_point> &points,
                    uint32_t layer,
                    std::vector<pcbdc_copper> extra = std::vector<pcbdc_copper>{}) {
      PackageAlternative option{std::move(label), first, std::move(extra)};
      option.remove_more.assign(path.begin() + 1, path.end());
      for (size_t i = 1; i < points.size(); ++i)
        if (points[i - 1].x != points[i].x || points[i - 1].y != points[i].y)
          option.add.push_back({points[i - 1].x, points[i - 1].y, points[i].x,
                                points[i].y, first.width_nm, 0, first.net,
                                layer});
      if (option.add.size() <= 8)
        result.push_back(std::move(option));
    };
    emit("rooted-path/direct", {a, b}, first.layers);
    for (int64_t offset :
         {0, 200'000, -200'000, 400'000, -400'000, 800'000, -800'000}) {
      emit("rooted-path/x/" + std::to_string(offset),
           {a, {a.x + offset, a.y}, {a.x + offset, b.y}, b}, first.layers);
      emit("rooted-path/y/" + std::to_string(offset),
           {a, {a.x, a.y + offset}, {b.x, a.y + offset}, b}, first.layers);
    }
    const auto allowed =
        c.db->design->nets()->Get(uint32_t(first.net))->allowed_layers();
    auto rules = c.db->design->rules();
    const auto full = (uint32_t(1) << c.db->design->layers()->size()) - 1;
    for (uint32_t layer = 0; layer < c.db->design->layers()->size(); ++layer) {
      if (!(allowed & (uint32_t(1) << layer)) ||
          !c.db->design->layers()->Get(layer)->routing() ||
          first.layers == (uint32_t(1) << layer))
        continue;
      for (int64_t shift : {600'000, 900'000, 1'200'000}) {
        const double len = std::hypot(double(first.x2 - first.x1),
                                      double(first.y2 - first.y1));
        if (!len)
          continue;
        pcbdc_point u{a.x + std::llround((first.x2 - first.x1) * shift / len),
                   a.y + std::llround((first.y2 - first.y1) * shift / len)};
        for (auto v : std::vector<pcbdc_point>{{b.x + shift, b.y},
                                            {b.x - shift, b.y},
                                            {b.x, b.y + shift},
                                            {b.x, b.y - shift}}) {
          std::vector<pcbdc_copper> extra{
              {u.x, u.y, u.x, u.y, rules->via_diameter_nm(),
               rules->via_drill_nm(), first.net, full},
              {v.x, v.y, v.x, v.y, rules->via_diameter_nm(),
               rules->via_drill_nm(), first.net, full},
              {a.x, a.y, u.x, u.y, first.width_nm, 0, first.net, first.layers},
              {v.x, v.y, b.x, b.y, first.width_nm, 0, first.net, first.layers}};
          emit("rooted-path/bridge/" + std::to_string(layer) + "/" +
                   std::to_string(shift) + "/" + std::to_string(v.x) + "/" +
                   std::to_string(v.y),
               {u, v}, uint32_t(1) << layer, std::move(extra));
        }
      }
    }
  }
  if (result.size() > max_alternatives)
    result.resize(max_alternatives);
  for (auto old : p.base_owned) {
    if (result.size() >= max_alternatives)
      break;
    if (old.drill_nm)
      continue;
    auto add_path = [&](const std::string &label, std::vector<pcbdc_point> points,
                        uint32_t layer, std::vector<pcbdc_copper> extra = {}) {
      PackageAlternative a{label, old, std::move(extra)};
      for (size_t i = 1; i < points.size(); ++i)
        if (points[i - 1].x != points[i].x || points[i - 1].y != points[i].y)
          a.add.push_back({points[i - 1].x, points[i - 1].y, points[i].x,
                           points[i].y, old.width_nm, 0, old.net, layer});
      result.push_back(std::move(a));
    };
    auto a = pcbdc_point{old.x1, old.y1}, b = pcbdc_point{old.x2, old.y2};
    for (int64_t offset :
         {50'000, -50'000, 200'000, -200'000, 600'000, -600'000}) {
      auto middle = pcbdc_point{(a.x + b.x) / 2, (a.y + b.y) / 2};
      if (std::abs(b.x - a.x) >= std::abs(b.y - a.y))
        middle.y += offset;
      else
        middle.x += offset;
      add_path("local-bend/" + std::to_string(offset), {a, middle, b},
               old.layers);
    }
    auto r = c.db->design->rules();
    auto allowed =
        c.db->design->nets()->Get(uint32_t(old.net))->allowed_layers();
    for (uint32_t l = 0; l < c.db->design->layers()->size(); ++l)
      if ((allowed & (uint32_t(1) << l)) &&
          c.db->design->layers()->Get(l)->routing() &&
          old.layers != (uint32_t(1) << l)) {
        for (int64_t offset : {600'000, -600'000}) {
          pcbdc_point u{a.x + (b.x - a.x) * 3 / 5, a.y + (b.y - a.y) * 3 / 5},
              v = b;
          if (std::abs(b.x - a.x) >= std::abs(b.y - a.y)) {
            u.y += offset;
            v.y += offset;
          } else {
            u.x += offset;
            v.x += offset;
          }
          auto full = c.db->design->layers()->size() == 32
                          ? UINT32_MAX
                          : (uint32_t(1) << c.db->design->layers()->size()) - 1;
          std::vector<pcbdc_copper> extra{
              {u.x, u.y, u.x, u.y, r->via_diameter_nm(), r->via_drill_nm(),
               old.net, full},
              {v.x, v.y, v.x, v.y, r->via_diameter_nm(), r->via_drill_nm(),
               old.net, full},
              {u.x, u.y, v.x, v.y, old.width_nm, 0, old.net, uint32_t(1) << l}};
          // The tracks on the pad's layer and the bridge on another layer are tested and laid together.
          PackageAlternative item{"via-bridge/" + std::to_string(l) + "/" +
                                      std::to_string(offset),
                                  old, std::move(extra)};
          item.add.push_back(
              {a.x, a.y, u.x, u.y, old.width_nm, 0, old.net, old.layers});
          item.add.push_back(
              {v.x, v.y, b.x, b.y, old.width_nm, 0, old.net, old.layers});
          result.push_back(std::move(item));
        }
      }
    for (const auto &migration : p.migrations)
      if ((migration.support &&
           copper_key(*migration.support) == copper_key(old)) ||
          (migration.prefix.drill_nm && migration.rooted_path.size() == 2 &&
           copper_key(migration.rooted_path.front()) == copper_key(old))) {
        const auto via = migration.prefix;
        const auto length =
            std::hypot(double(old.x2 - old.x1), double(old.y2 - old.y1));
        if (!length)
          continue;
        const double dx = (old.x2 - old.x1) / length,
                     dy = (old.y2 - old.y1) / length;
        for (int64_t normal :
             {-400'000, -200'000, 0, 200'000, 400'000, 800'000, 1'200'000})
          for (int64_t tangent : {-600'000, -300'000, 0, 300'000, 600'000}) {
            if (!normal && !tangent)
              continue;
            pcbdc_point site{std::llround(via.x1 + dx * normal - dy * tangent),
                          std::llround(via.y1 + dy * normal + dx * tangent)};
            PackageAlternative option;
            option.label = "attached-via/" + std::to_string(normal) + "/" +
                           std::to_string(tangent);
            option.remove = old;
            option.remove_more = {via};
            auto moved = via;
            moved.x1 = moved.x2 = site.x;
            moved.y1 = moved.y2 = site.y;
            option.add = {{old.x1, old.y1, site.x, site.y, old.width_nm, 0,
                           old.net, old.layers},
                          moved};
            std::set<CopperKey> added;
            for (const auto &contact : p.contacts) {
              bool touches = contact.copper
                                 ? copper_contact(via, *contact.copper)
                                 : copper_pad_contact(c, contact.pad, via);
              auto layers = contact.layers & allowed;
              if (!touches || !layers)
                continue;
              pcbdc_point target{};
              int64_t width = old.width_nm;
              if (contact.copper) {
                auto other = *contact.copper;
                auto vx = double(other.x2 - other.x1),
                     vy = double(other.y2 - other.y1), den = vx * vx + vy * vy;
                auto t = den ? std::clamp(((via.x1 - other.x1) * vx +
                                           (via.y1 - other.y1) * vy) /
                                              den,
                                          0.0, 1.0)
                             : 0;
                target = {std::llround(other.x1 + t * vx),
                          std::llround(other.y1 + t * vy)};
                if (!other.drill_nm)
                  width = std::max(width, other.width_nm);
              } else
                target = c.pad(contact.pad);
              uint32_t layer =
                  std::popcount(layers) == 1
                      ? layers
                      : (old.layers & layers
                             ? old.layers & layers
                             : uint32_t(1) << std::countr_zero(layers));
              pcbdc_copper wire{site.x, site.y, target.x, target.y,
                             width,  0,      old.net,  layer};
              if ((site.x != target.x || site.y != target.y) &&
                  added.insert(copper_key(wire)).second)
                option.add.push_back(wire);
            }
            if (option.add.size() <= 8)
              result.push_back(std::move(option));
          }
      }
    if (result.size() >= max_alternatives) {
      result.resize(max_alternatives);
      break;
    }
  }
  return result;
}
inline uint16_t required_version(const PackageStore &s) {
  for (const auto &p : s.plans)
    for (const auto &m : p.migrations)
      if (!m.rooted_path.empty())
        return 4;
  for (const auto &p : s.plans)
    if (p.escape_capture)
      return 3;
  for (const auto &p : s.plans)
    if (!p.template_targets.empty())
      return 2;
  return 1;
}
inline bool prepare(Candidate &c, uint64_t id, Deadline &deadline,
                    const std::vector<uint32_t> &targets = {}) {
  current(c);
  require(bool(c.packages), "No package ownership store");
  auto store = std::make_shared<PackageStore>(*c.packages);
  auto &p = find(*store, id);
  require(p.active && owned_present(c, p),
          "Package ownership is inactive or stale");
  p.template_targets = targets;
  std::sort(p.template_targets.begin(), p.template_targets.end());
  require(std::adjacent_find(p.template_targets.begin(),
                             p.template_targets.end()) ==
              p.template_targets.end(),
          "Duplicate package template target");
  for (auto pad : p.template_targets)
    require(std::any_of(p.migrations.begin(), p.migrations.end(),
                        [&](const auto &m) { return m.pad == pad; }),
            "Package template target has no proven owned prefix");
  store->version = required_version(*store);
  auto key = dependency(c, p);
  const bool reused = p.dependency == key && !p.alternatives.empty();
  p.contacts = contacts(c, p, deadline);
  if (!reused) {
    auto view = p;
    if (!p.template_targets.empty()) {
      view.base_owned.clear();
      for (const auto &m : p.migrations)
        if (has(p.template_targets, m.pad))
          view.base_owned.push_back(m.prefix);
    }
    p.alternatives = alternatives(c, view);
  }
  p.dependency = key;
  invalidate_proposals(*store, id);
  for (uint32_t i = 0; i < p.alternatives.size(); ++i) {
    deadline.check();
    PackageProposal proposal;
    proposal.plan_id = id;
    proposal.alternative = i;
    proposal.source_physical = c.digest();
    proposal.certificate = c.repair_contract->digest;
    proposal.dependency = key;
    proposal.ownership = ownership(p);
    try {
      (void)trial(c, p, materialize(p, p.alternatives[i]), deadline);
      proposal.precheck = "legal";
    } catch (const std::runtime_error &e) {
      proposal.precheck = e.what();
    }
    proposal.token = proposal_token(proposal);
    store->proposals.push_back(std::move(proposal));
    require(store->proposals.size() <= max_proposals,
            "Package proposal memory budget exceeded");
  }
  deadline.check();
  c.packages = store;
  return reused;
}
inline void apply(Candidate &c, const std::string &token, Deadline &deadline) {
  current(c);
  require(bool(c.packages), "No package ownership store");
  auto store = std::make_shared<PackageStore>(*c.packages);
  auto it = std::find_if(store->proposals.begin(), store->proposals.end(),
                         [&](const auto &p) { return p.token == token; });
  require(it != store->proposals.end(), "Unknown/stale package proposal token");
  const auto proposal = *it;
  auto &p = find(*store, proposal.plan_id);
  require(p.generation < std::numeric_limits<uint32_t>::max(),
          "Package generation budget exceeded");
  require(
      p.active && proposal.source_physical == c.digest() &&
          proposal.certificate == c.repair_contract->digest &&
          proposal.dependency == dependency(c, p) &&
          proposal.ownership == ownership(p) &&
          proposal.token == proposal_token(proposal),
      "Stale package proposal dependency, ownership or checked certificate");
  require(proposal.alternative < p.alternatives.size(),
          "Invalid package alternative");
  // The boundary is computed again from the current copper. A stored list of contacts, even
  // one checked earlier, is not enough to allow removing copper.
  p.contacts = contacts(c, p, deadline);
  auto owned = materialize(p, p.alternatives[proposal.alternative]);
  auto state = trial(c, p, owned, deadline);
  Hash lineage;
  text_hash(lineage, p.lineage);
  text_hash(lineage, proposal.token);
  p.lineage = lineage.finish();
  p.owned = std::move(owned);
  ++p.generation;
  Candidate staged = c;
  staged.routing = state;
  p.dependency = dependency(staged, p);
  invalidate_proposals(*store, p.id);
  staged.packages = store;
  bind_authority(staged, *state);
  staged.global_plan.reset();
  staged.channel_resources.reset();
  deadline.check();
  access_routing_change(staged);
  c = std::move(staged);
}
} // namespace package

// ---- Part 6: validation of a whole store ----
namespace package {
inline void write_text(std::ostream &out, const std::string &s) {
  out << '"';
  for (unsigned char ch : s) {
    if (ch == '"' || ch == '\\')
      out << '\\' << char(ch);
    else if (ch < 32)
      out << "\\u00" << "0123456789abcdef"[ch >> 4]
          << "0123456789abcdef"[ch & 15];
    else
      out << char(ch);
  }
  out << '"';
}
inline void vector_hash(Hash &h, const std::vector<pcbdc_copper> &v) {
  h.integer(v.size());
  for (auto m : v)
    metal_hash(h, m);
}
inline std::string store_digest(const PackageStore &s) {
  Hash h;
  h.integer(s.version);
  h.integer(s.next_id);
  h.integer(s.plans.size());
  for (const auto &p : s.plans) {
    h.integer(p.id);
    h.integer(p.generation);
    h.integer(p.active);
    for (const auto *v : {&p.components, &p.terminals}) {
      h.integer(v->size());
      for (auto i : *v)
        h.integer(i);
    }
    vector_hash(h, p.base_owned);
    vector_hash(h, p.owned);
    for (auto v : {p.region.x1, p.region.y1, p.region.x2, p.region.y2})
      h.integer(v);
    for (const auto *v : {&p.source_physical, &p.source_board, &p.dependency,
                          &p.lineage, &p.invalidation_reason})
      text_hash(h, *v);
    h.integer(p.contacts.size());
    for (const auto &b : p.contacts) {
      h.integer(b.pad);
      h.integer(b.terminal);
      h.integer(b.layers);
      h.integer(b.net);
      h.integer(b.usable);
      h.integer(bool(b.copper));
      if (b.copper)
        metal_hash(h, *b.copper);
    }
    h.integer(p.migrations.size());
    for (const auto &m : p.migrations) {
      h.integer(m.pad);
      metal_hash(h, m.original);
      metal_hash(h, m.prefix);
      h.integer(bool(m.remainder));
      if (m.remainder)
        metal_hash(h, *m.remainder);
      if (s.version >= 4)
        vector_hash(h, m.rooted_path);
      if (s.version >= 3) {
        h.integer(bool(m.support));
        if (m.support)
          metal_hash(h, *m.support);
      }
    }
    h.integer(p.alternatives.size());
    if (s.version >= 2) {
      h.integer(p.template_targets.size());
      for (auto id : p.template_targets)
        h.integer(id);
    }
    if (s.version >= 3)
      h.integer(p.escape_capture);
    for (const auto &a : p.alternatives) {
      text_hash(h, a.label);
      metal_hash(h, a.remove);
      vector_hash(h, a.add);
      if (s.version >= 3)
        vector_hash(h, a.remove_more);
    }
  }
  h.integer(s.proposals.size());
  for (const auto &p : s.proposals) {
    h.integer(p.plan_id);
    h.integer(p.alternative);
    for (const auto *v : {&p.token, &p.source_physical, &p.certificate,
                          &p.dependency, &p.ownership, &p.precheck})
      text_hash(h, *v);
  }
  return h.finish();
}
inline bool hex(const std::string &s) {
  return s.size() == 64 &&
         s.find_first_not_of("0123456789abcdef") == std::string::npos;
}
inline void validate_metal(const Candidate &c, const pcbdc_copper &m) {
  for (auto v : {m.x1, m.y1, m.x2, m.y2})
    coordinate(v);
  require(m.net >= 0 && uint32_t(m.net) < c.db->design->nets()->size() &&
              m.width_nm > 0 && m.width_nm <= 10'000'000 && m.drill_nm >= 0 &&
              m.drill_nm < m.width_nm,
          "Invalid package copper record");
  auto full = c.db->design->layers()->size() == 32
                  ? UINT32_MAX
                  : (uint32_t(1) << c.db->design->layers()->size()) - 1;
  require(m.layers && !(m.layers & ~full) &&
              (m.drill_nm
                   ? (m.layers == full && m.x1 == m.x2 && m.y1 == m.y2 &&
                      m.width_nm >= c.db->design->rules()->via_diameter_nm() &&
                      m.drill_nm >= c.db->design->rules()->via_drill_nm() &&
                      m.width_nm - m.drill_nm >=
                          2 * c.db->design->rules()->annular_nm())
                   : std::popcount(m.layers) == 1),
          "Invalid package layer/transition record");
}
inline void validate_store(const Candidate &c, const PackageStore &s) {
  const uint16_t expected_version = required_version(s);
  require(s.version == expected_version,
          "Package selector snapshot version mismatch");
  require(c.routing && s.next_id && s.plans.size() <= max_plans &&
              s.proposals.size() <= max_proposals,
          "Invalid package store size/state");
  std::set<uint64_t> ids;
  std::set<uint32_t> owners;
  std::set<CopperKey> claimed;
  size_t metal_count = 0;
  for (const auto &p : s.plans) {
    require(p.id && p.id < s.next_id && ids.insert(p.id).second &&
                !p.components.empty() && p.components.size() <= 16,
            "Invalid package plan identity");
    require(std::is_sorted(p.components.begin(), p.components.end()) &&
                std::adjacent_find(p.components.begin(), p.components.end()) ==
                    p.components.end(),
            "Invalid package component ordering");
    for (auto i : p.components) {
      require(i < c.db->design->components()->size(),
              "Invalid package component identity");
      if (p.active)
        require(owners.insert(i).second, "Overlapping active package owners");
    }
    std::vector<uint32_t> expected;
    for (auto i : p.components) {
      auto comp = c.db->design->components()->Get(i);
      for (uint32_t pad = comp->first_pad();
           pad < comp->first_pad() + comp->pad_count(); ++pad) {
        auto n = c.db->design->pads()->Get(pad)->net();
        if (n >= 0 && c.db->net_offsets[uint32_t(n) + 1] -
                              c.db->net_offsets[uint32_t(n)] >
                          1)
          expected.push_back(pad);
      }
    }
    std::sort(expected.begin(), expected.end());
    require(p.terminals == expected, "Incomplete package terminal obligations");
    require(
        std::is_sorted(p.template_targets.begin(), p.template_targets.end()) &&
            std::adjacent_find(p.template_targets.begin(),
                               p.template_targets.end()) ==
                p.template_targets.end(),
        "Invalid package template selector");
    for (auto id : p.template_targets)
      require(std::any_of(p.migrations.begin(), p.migrations.end(),
                          [&](const auto &m) { return m.pad == id; }),
              "Unproven package template selector");
    require(!p.owned.empty() && p.owned.size() <= max_owned &&
                !p.base_owned.empty() && p.base_owned.size() <= max_owned &&
                !p.contacts.empty() && p.contacts.size() <= max_contacts &&
                p.migrations.size() == p.base_owned.size() &&
                p.alternatives.size() <= max_alternatives &&
                p.invalidation_reason.size() < 256 && hex(p.source_physical) &&
                hex(p.source_board) && hex(p.dependency) && hex(p.lineage),
            "Invalid package contract metadata");
    for (auto v : {p.region.x1, p.region.y1, p.region.x2, p.region.y2})
      coordinate(v);
    require(p.region.x1 < p.region.x2 && p.region.y1 < p.region.y2,
            "Invalid package dependency region");
    auto planes = declared_plane_nets(*c.db);
    for (const auto *v : {&p.owned, &p.base_owned}) {
      (void)keys(*v);
      metal_count += v->size();
      for (auto m : *v) {
        validate_metal(c, m);
        require(!planes[uint32_t(m.net)] && inside(p.region, {m.x1, m.y1}) &&
                    inside(p.region, {m.x2, m.y2}),
                "Package claims a protected plane or out-of-region record");
      }
    }
    for (size_t i = 0; i < p.migrations.size(); ++i) {
      const auto &m = p.migrations[i];
      require(has(p.terminals, m.pad) &&
                  copper_key(m.prefix) == copper_key(p.base_owned[i]),
              "Invalid checked prefix migration");
      validate_metal(c, m.original);
      validate_metal(c, m.prefix);
      auto at = c.pad(m.pad);
      if (!m.rooted_path.empty()) {
        require(p.escape_capture && !m.remainder && !m.support &&
                    m.rooted_path.size() <= 8 &&
                    copper_key(m.original) == copper_key(m.prefix) &&
                    copper_key(m.rooted_path.back()) == copper_key(m.prefix),
                "Invalid checked rooted path migration");
        const auto base_keys = keys(p.base_owned);
        pcbdc_point end{m.rooted_path.front().x1, m.rooted_path.front().y1};
        if (p.active && c.routing->pose_digest == c.pose_digest())
          require(end.x == at.x && end.y == at.y,
                  "Rooted path lost package terminal");
        std::set<CopperKey> seen;
        for (auto step : m.rooted_path) {
          validate_metal(c, step);
          require(step.net == c.db->design->pads()->Get(m.pad)->net() &&
                      base_keys.contains(copper_key(step)) &&
                      seen.insert(copper_key(step)).second &&
                      step.x1 == end.x && step.y1 == end.y,
                  "Unowned, discontinuous or cyclic package path");
          end = {step.x2, step.y2};
        }
        continue;
      }
      if (m.original.drill_nm) {
        require(p.escape_capture && m.support && !m.remainder &&
                    copper_key(m.original) == copper_key(m.prefix),
                "Invalid attached-via migration");
        require(m.original.net == c.db->design->pads()->Get(m.pad)->net(),
                "Attached via changes root net identity");
        validate_metal(c, *m.support);
        require(!m.support->drill_nm && m.support->net == m.original.net &&
                    keys(p.base_owned).contains(copper_key(*m.support)) &&
                    m.support->x2 == m.original.x1 &&
                    m.support->y2 == m.original.y1,
                "Attached via lacks its owned supporting escape");
        if (p.active && c.routing->pose_digest == c.pose_digest())
          require(m.support->x1 == at.x && m.support->y1 == at.y,
                  "Attached via lost its package root");
        continue;
      }
      require(!m.support, "Trace migration has unexpected via support");
      if (p.active && c.routing->pose_digest == c.pose_digest())
        require((m.prefix.x1 == at.x && m.prefix.y1 == at.y) ||
                    (m.prefix.x2 == at.x && m.prefix.y2 == at.y),
                "Active package prefix moved away from its terminal");
      require(m.original.net == c.db->design->pads()->Get(m.pad)->net() &&
                  m.prefix.net == m.original.net &&
                  m.prefix.layers == m.original.layers &&
                  m.prefix.width_nm == m.original.width_nm,
              "Migration altered conductor policy");
      if (m.remainder) {
        const auto &r = *m.remainder;
        validate_metal(c, r);
        require(r.net == m.original.net && r.layers == m.original.layers &&
                    r.width_nm == m.original.width_nm && !r.drill_nm &&
                    r.x1 == m.prefix.x2 && r.y1 == m.prefix.y2,
                "Invalid package prefix partition");
        const auto a = geo::point({m.original.x1, m.original.y1}),
                   b = geo::point({m.original.x2, m.original.y2});
        require(geo::point_segment(geo::point({m.prefix.x1, m.prefix.y1}), a,
                                   b) < 1 &&
                    geo::point_segment(geo::point({m.prefix.x2, m.prefix.y2}),
                                       a, b) < 1 &&
                    geo::point_segment(geo::point({r.x2, r.y2}), a, b) < 1,
                "Noncollinear migration partition");
        auto partition = m.original;
        partition.x1 = m.prefix.x1;
        partition.y1 = m.prefix.y1;
        partition.x2 = r.x2;
        partition.y2 = r.y2;
        require(copper_key(partition) == copper_key(m.original),
                "Incomplete migration conductor partition");
      } else
        require(copper_key(m.prefix) == copper_key(m.original),
                "Migration dropped a conductor remainder");
    }
    for (const auto &b : p.contacts) {
      require(has(p.terminals, b.terminal) &&
                  b.net == c.db->design->pads()->Get(b.terminal)->net() &&
                  b.layers && (b.pad != none) != bool(b.copper),
              "Invalid package boundary identity");
      const auto full =
          c.db->design->layers()->size() == 32
              ? UINT32_MAX
              : (uint32_t(1) << c.db->design->layers()->size()) - 1;
      require(!(b.layers & ~full), "Unknown package contact layer");
      if (b.pad != none)
        require(b.pad < c.db->design->pads()->size() &&
                    !has(p.components,
                         c.db->design->pads()->Get(b.pad)->component()) &&
                    c.db->design->pads()->Get(b.pad)->net() == b.net,
                "Invalid external package pad");
      else {
        validate_metal(c, *b.copper);
        require(b.copper->net == b.net, "Mixed-net package contact");
      }
    }
    for (const auto &a : p.alternatives) {
      require(a.label.size() < 256 && !a.add.empty() && a.add.size() <= 8 &&
                  keys(p.base_owned).contains(copper_key(a.remove)),
              "Invalid package alternative delta");
      require(a.remove_more.size() <= 8 &&
                  (a.remove_more.empty() || p.escape_capture),
              "Invalid auxiliary package removals");
      auto base = keys(p.base_owned);
      auto extra = keys(a.remove_more);
      for (auto key : extra)
        require(key != copper_key(a.remove) && base.contains(key),
                "Alternative removes unowned auxiliary copper");
      for (auto m : a.remove_more)
        require(m.net == a.remove.net, "Auxiliary package removal changes net");
      for (auto m : a.add) {
        validate_metal(c, m);
        require(m.net == a.remove.net, "Alternative changes net identity");
      }
      metal_count += a.add.size();
      metal_count += a.remove_more.size();
    }
    if (p.active) {
      require(owned_present(c, p),
              "Active package ownership lost its exact unique records");
      for (auto m : p.owned)
        require(claimed.insert(copper_key(m)).second,
                "Copper has two package owners");
    }
  }
  require(metal_count <= 262'144, "Package payload memory budget exceeded");
  std::set<std::string> tokens;
  for (const auto &proposal : s.proposals) {
    auto plan =
        std::find_if(s.plans.begin(), s.plans.end(),
                     [&](const auto &p) { return p.id == proposal.plan_id; });
    require(plan != s.plans.end() &&
                proposal.alternative < plan->alternatives.size() &&
                proposal.precheck.size() < 1024 &&
                hex(proposal.source_physical) && hex(proposal.certificate) &&
                hex(proposal.dependency) && hex(proposal.ownership) &&
                proposal.token == proposal_token(proposal) &&
                tokens.insert(proposal.token).second,
            "Invalid/stale package proposal payload");
  }
}
} // namespace package

// ---- Part 7: hooks for the router ----
// Called when an evaluation replaces the candidate's routing. A plan becomes inactive when a
// pad it starts from has moved, or when a placement change removed its owned copper. Routing
// that would drop owned copper for any other reason is refused.
void package_routing_change(Candidate &c,
                            const std::shared_ptr<const RouteState> &state) {
  if (!c.packages)
    return;
  auto store = std::make_shared<PackageStore>(*c.packages);
  Candidate trial = c;
  trial.routing = state;
  for (auto &p : store->plans)
    if (p.active) {
      bool owner_moved = false;
      for (const auto &m : p.migrations) {
        auto at = c.pad(m.pad);
        const auto root = !m.rooted_path.empty() ? m.rooted_path.front()
                          : m.support            ? *m.support
                                                 : m.prefix;
        owner_moved |= !((at.x == root.x1 && at.y == root.y1) ||
                         (at.x == root.x2 && at.y == root.y2));
      }
      if (owner_moved) {
        p.active = false;
        p.invalidation_reason = "owner-pose-invalidation";
        package::invalidate_proposals(*store, p.id);
        continue;
      }
      if (package::owned_present(trial, p))
        continue;
      bool local_pose_change = false;
      const auto area = package::influence(c, p);
      if (c.dirty && c.routing && c.routing->pose_digest != c.pose_digest())
        for (const auto &r : c.dirty->regions)
          local_pose_change |= r.before.meets(area) || r.after.meets(area);
      require(local_pose_change, "Routing would discard owned package copper; "
                                 "use a package transaction");
      p.active = false;
      p.invalidation_reason = "local-pose-invalidation";
      package::invalidate_proposals(*store, p.id);
    }
  c.packages = store;
}

std::string package_routing_identity(const Candidate &c) {
  Hash h;
  if (c.packages)
    for (const auto &p : c.packages->plans) {
      h.integer(p.id);
      h.integer(p.active);
      if (p.active)
        package::text_hash(h, package::ownership(p));
    }
  return h.finish();
}

// ---- Part 8: saving and restoring ----
namespace package {
inline flatbuffers::Offset<ir::Copper>
save_metal(flatbuffers::FlatBufferBuilder &b, pcbdc_copper m) {
  ir::Point a(m.x1, m.y1), z(m.x2, m.y2);
  return ir::CreateCopper(b, &a, &z, m.width_nm, m.drill_nm, m.net, m.layers);
}
inline auto save_metals(flatbuffers::FlatBufferBuilder &b,
                        const std::vector<pcbdc_copper> &v) {
  std::vector<flatbuffers::Offset<ir::Copper>> offsets;
  for (auto m : v)
    offsets.push_back(save_metal(b, m));
  return b.CreateVector(offsets);
}
inline std::string read_text(const flatbuffers::String *s, size_t limit = 64) {
  require(s && s->size() <= limit, "Invalid package string size");
  return s->str();
}
inline pcbdc_copper read_metal(const ir::Copper *m, size_t &budget) {
  require(m && m->a() && m->b() && ++budget <= 262'144,
          "Invalid/excessive package copper payload");
  return {m->a()->x(),   m->a()->y(),   m->b()->x(), m->b()->y(),
          m->width_nm(), m->drill_nm(), m->net(),    m->layers()};
}
template <class Vector>
std::vector<pcbdc_copper> read_metals(const Vector *v, size_t &budget,
                                   size_t limit = max_owned) {
  require(v && v->size() <= limit, "Excessive package copper vector");
  std::vector<pcbdc_copper> result;
  for (auto m : *v)
    result.push_back(read_metal(m, budget));
  return result;
}
} // namespace package

flatbuffers::Offset<ir::PackageStore>
save_packages(flatbuffers::FlatBufferBuilder &b, const Candidate &c) {
  if (!c.packages)
    return {};
  package::validate_store(c, *c.packages);
  std::vector<flatbuffers::Offset<ir::PackagePlan>> plans;
  for (const auto &p : c.packages->plans) {
    std::vector<flatbuffers::Offset<ir::PackageContact>> contacts;
    for (const auto &v : p.contacts)
      contacts.push_back(
          ir::CreatePackageContact(b, v.pad,
                                   v.copper ? package::save_metal(b, *v.copper)
                                            : flatbuffers::Offset<ir::Copper>{},
                                   v.net, v.layers, v.terminal, v.usable));
    std::vector<flatbuffers::Offset<ir::PackageMigration>> migrations;
    for (const auto &v : p.migrations)
      migrations.push_back(ir::CreatePackageMigration(
          b, v.pad, package::save_metal(b, v.original),
          package::save_metal(b, v.prefix),
          v.remainder ? package::save_metal(b, *v.remainder)
                      : flatbuffers::Offset<ir::Copper>{},
          v.support ? package::save_metal(b, *v.support)
                    : flatbuffers::Offset<ir::Copper>{},
          package::save_metals(b, v.rooted_path)));
    std::vector<flatbuffers::Offset<ir::PackageAlternative>> alternatives;
    for (const auto &v : p.alternatives)
      alternatives.push_back(ir::CreatePackageAlternative(
          b, b.CreateString(v.label), package::save_metal(b, v.remove),
          package::save_metals(b, v.add),
          package::save_metals(b, v.remove_more)));
    auto components = b.CreateVector(p.components),
         terminals = b.CreateVector(p.terminals);
    auto base = package::save_metals(b, p.base_owned),
         owned = package::save_metals(b, p.owned);
    auto cv = b.CreateVector(contacts);
    auto mv = b.CreateVector(migrations);
    auto av = b.CreateVector(alternatives);
    auto tv = b.CreateVector(p.template_targets);
    auto source = b.CreateString(p.source_physical),
         board = b.CreateString(p.source_board),
         dependency = b.CreateString(p.dependency),
         lineage = b.CreateString(p.lineage),
         reason = b.CreateString(p.invalidation_reason);
    ir::Point a(p.region.x1, p.region.y1), z(p.region.x2, p.region.y2);
    ir::PackagePlanBuilder plan(b);
    plan.add_id(p.id);
    plan.add_components(components);
    plan.add_terminals(terminals);
    plan.add_base_owned(base);
    plan.add_owned(owned);
    plan.add_contacts(cv);
    plan.add_migrations(mv);
    plan.add_region_a(&a);
    plan.add_region_b(&z);
    plan.add_source_physical_digest(source);
    plan.add_source_board_sha256(board);
    plan.add_dependency_key(dependency);
    plan.add_lineage_digest(lineage);
    plan.add_generation(p.generation);
    plan.add_active(p.active);
    plan.add_escape_capture(p.escape_capture);
    plan.add_invalidation_reason(reason);
    plan.add_alternatives(av);
    if (!p.template_targets.empty())
      plan.add_template_targets(tv);
    plans.push_back(plan.Finish());
  }
  std::vector<flatbuffers::Offset<ir::PackageProposal>> proposals;
  for (const auto &p : c.packages->proposals)
    proposals.push_back(ir::CreatePackageProposal(
        b, b.CreateString(p.token), p.plan_id, p.alternative,
        b.CreateString(p.source_physical), b.CreateString(p.certificate),
        b.CreateString(p.dependency), b.CreateString(p.ownership),
        b.CreateString(p.precheck)));
  return ir::CreatePackageStore(
      b, c.packages->version, c.packages->next_id, b.CreateVector(plans),
      b.CreateVector(proposals),
      b.CreateString(package::store_digest(*c.packages)));
}

void restore_packages(Candidate &c, const ir::PackageStore *input) {
  if (!input)
    return;
  require(input->version() >= 1 && input->version() <= 4,
          "Unsupported package ownership snapshot version");
  require(input->plans()->size() <= package::max_plans &&
              input->proposals()->size() <= package::max_proposals,
          "Package snapshot count budget exceeded");
  auto store = std::make_shared<PackageStore>();
  store->version = input->version();
  store->next_id = input->next_id();
  size_t budget = 0;
  for (auto raw : *input->plans()) {
    require(raw->components()->size() <= 16 &&
                raw->terminals()->size() <= c.db->design->pads()->size() &&
                raw->contacts()->size() <= package::max_contacts &&
                raw->migrations()->size() <= package::max_owned &&
                raw->alternatives()->size() <= package::max_alternatives,
            "Package snapshot payload budget exceeded");
    budget += raw->terminals()->size() + raw->contacts()->size();
    require(budget <= 262'144, "Package snapshot memory budget exceeded");
    PackagePlan p;
    p.id = raw->id();
    p.escape_capture = raw->escape_capture();
    if (raw->template_targets()) {
      require(raw->template_targets()->size() <= c.db->design->pads()->size(),
              "Package selector size budget exceeded");
      p.template_targets.assign(raw->template_targets()->begin(),
                                raw->template_targets()->end());
    }
    p.components.assign(raw->components()->begin(), raw->components()->end());
    p.terminals.assign(raw->terminals()->begin(), raw->terminals()->end());
    p.base_owned = package::read_metals(raw->base_owned(), budget);
    p.owned = package::read_metals(raw->owned(), budget);
    for (auto v : *raw->contacts()) {
      PackageContact b;
      b.pad = v->pad();
      b.terminal = v->terminal();
      b.layers = v->layers();
      b.net = v->net();
      b.usable = v->usable();
      if (v->copper())
        b.copper = package::read_metal(v->copper(), budget);
      p.contacts.push_back(b);
    }
    for (auto v : *raw->migrations()) {
      PackageMigration m;
      m.pad = v->pad();
      m.original = package::read_metal(v->original(), budget);
      m.prefix = package::read_metal(v->prefix(), budget);
      if (v->remainder())
        m.remainder = package::read_metal(v->remainder(), budget);
      if (v->support())
        m.support = package::read_metal(v->support(), budget);
      if (v->rooted_path())
        m.rooted_path = package::read_metals(v->rooted_path(), budget, 8);
      p.migrations.push_back(m);
    }
    p.region = {raw->region_a()->x(), raw->region_a()->y(),
                raw->region_b()->x(), raw->region_b()->y()};
    p.source_physical = package::read_text(raw->source_physical_digest());
    p.source_board = package::read_text(raw->source_board_sha256());
    p.dependency = package::read_text(raw->dependency_key());
    p.lineage = package::read_text(raw->lineage_digest());
    p.generation = raw->generation();
    p.active = raw->active();
    p.invalidation_reason = package::read_text(raw->invalidation_reason(), 255);
    for (auto v : *raw->alternatives()) {
      p.alternatives.push_back({package::read_text(v->label(), 255),
                                package::read_metal(v->remove(), budget),
                                package::read_metals(v->add(), budget, 8)});
      if (v->remove_more())
        p.alternatives.back().remove_more =
            package::read_metals(v->remove_more(), budget, 8);
    }
    store->plans.push_back(std::move(p));
  }
  for (auto v : *input->proposals())
    store->proposals.push_back({package::read_text(v->token()),
                                package::read_text(v->source_physical_digest()),
                                package::read_text(v->certificate_digest()),
                                package::read_text(v->dependency_key()),
                                package::read_text(v->ownership_digest()),
                                package::read_text(v->precheck(), 1023),
                                v->plan_id(), v->alternative()});
  package::validate_store(c, *store);
  require(package::store_digest(*store) == package::read_text(input->digest()),
          "Package ownership snapshot digest mismatch");
  c.packages = store;
}

// ---- Part 9: report ----
std::string package_report(const Candidate &c) {
  std::ostringstream out;
  out << "{\"version\":" << (c.packages ? c.packages->version : 1)
      << ",\"unowned_copper\":\"unproven/protected from "
         "package removal\",\"plans\":[";
  if (c.packages)
    for (size_t i = 0; i < c.packages->plans.size(); ++i) {
      const auto &p = c.packages->plans[i];
      if (i)
        out << ',';
      out << "{\"id\":" << p.id << ",\"generation\":" << p.generation
          << ",\"active\":" << (p.active ? "true" : "false")
          << ",\"ownership_current\":"
          << (package::owned_present(c, p) ? "true" : "false")
          << ",\"template_reusable\":"
          << (p.active && package::dependency(c, p) == p.dependency ? "true"
                                                                    : "false")
          << ",\"dependency_key\":\"" << p.dependency
          << "\",\"lineage_digest\":\"" << p.lineage
          << "\",\"source_physical_digest\":\"" << p.source_physical
          << "\",\"source_board_sha256\":\"" << p.source_board
          << "\",\"zone_fill_verified\":false,\"power_drop_verified\":false,"
             "\"components\":[";
      for (size_t j = 0; j < p.components.size(); ++j) {
        if (j)
          out << ',';
        out << p.components[j];
      }
      out << "],\"geometry_region\":{\"x1\":" << p.region.x1
          << ",\"y1\":" << p.region.y1 << ",\"x2\":" << p.region.x2
          << ",\"y2\":" << p.region.y2 << '}';
      auto area = package::influence(c, p);
      out << ",\"dependency_region\":{\"x1\":" << area.x1
          << ",\"y1\":" << area.y1 << ",\"x2\":" << area.x2
          << ",\"y2\":" << area.y2 << '}';
      std::set<CopperKey> covered;
      for (const auto &a : p.alternatives)
        covered.insert(copper_key(a.remove));
      for (const auto &a : p.alternatives)
        for (auto m : a.remove_more)
          covered.insert(copper_key(m));
      out << ",\"escape_capture\":" << (p.escape_capture ? "true" : "false");
      out << ",\"template_target_pads\":[";
      for (size_t j = 0; j < p.template_targets.size(); ++j) {
        if (j)
          out << ',';
        out << p.template_targets[j];
      }
      out << "],\"template_count\":" << p.alternatives.size()
          << ",\"template_limit\":" << package::max_alternatives
          << ",\"template_base_objects\":" << p.base_owned.size()
          << ",\"template_objects_covered\":" << covered.size()
          << ",\"template_scope\":\"Bounded single-prefix deltas, checked "
             "jointly against all owned copper\",\"terminal_obligations\":[";
      for (size_t j = 0; j < p.terminals.size(); ++j) {
        auto id = p.terminals[j];
        auto raw = c.db->design->pads()->Get(id);
        auto n = c.db->design->nets()->Get(uint32_t(raw->net()));
        if (j)
          out << ',';
        bool plane = false;
        for (auto z : *c.db->design->planes())
          plane |= int32_t(z->net()) == raw->net();
        bool owns = false;
        for (const auto &m : p.migrations)
          owns |= m.pad == id;
        out << "{\"pad\":" << id << ",\"net\":" << raw->net()
            << ",\"allowed_layers\":" << n->allowed_layers()
            << ",\"minimum_width_nm\":" << n->width_nm()
            << ",\"preferred_width_nm\":" << n->preferred_width_nm()
            << ",\"clearance_nm\":" << n->clearance_nm()
            << ",\"reference_plane\":" << (plane ? "true" : "false")
            << ",\"access\":\""
            << (owns    ? "owned-checked-prefix"
                : plane ? "protected-plane-access"
                        : "unclaimed")
            << "\"}";
      }
      out << "],\"owned_copper\":[";
      for (size_t j = 0; j < p.owned.size(); ++j) {
        if (j)
          out << ',';
        package::write_metal(out, p.owned[j]);
      }
      out << "],\"via_exclusions\":[";
      bool first_via = true;
      for (auto m : p.owned)
        if (m.drill_nm) {
          if (!first_via)
            out << ',';
          first_via = false;
          auto r = c.db->design->rules();
          out << "{\"x\":" << m.x1 << ",\"y\":" << m.y1
              << ",\"layers\":" << m.layers
              << ",\"copper_radius_nm\":" << (m.width_nm + 1) / 2
              << ",\"drill_radius_nm\":" << (m.drill_nm + 1) / 2
              << ",\"copper_clearance_nm\":"
              << c.db->design->nets()->Get(uint32_t(m.net))->clearance_nm()
              << ",\"hole_clearance_nm\":" << r->hole_clearance_nm()
              << ",\"pad_hole_clearance_nm\":" << r->pad_hole_clearance_nm()
              << ",\"same_net_pad_clearance_nm\":"
              << r->same_net_pad_clearance_nm() << '}';
        }
      out << "],\"contacts\":[";
      for (size_t j = 0; j < p.contacts.size(); ++j) {
        const auto &b = p.contacts[j];
        if (j)
          out << ',';
        auto source = c.pad(b.terminal);
        pcbdc_point target =
            b.copper ? pcbdc_point{b.copper->x1, b.copper->y1} : c.pad(b.pad);
        out << "{\"terminal\":" << b.terminal << ",\"pad\":" << b.pad
            << ",\"net\":" << b.net << ",\"layers\":" << b.layers
            << ",\"rooted_external_region\":" << (b.usable ? "true" : "false")
            << ",\"reference_vector\":{\"dx\":" << target.x - source.x
            << ",\"dy\":" << target.y - source.y
            << "},\"direction_policy\":\"Any exact-legal approach to the "
               "retained conductive region\",\"copper\":";
        if (b.copper)
          package::write_metal(out, *b.copper);
        else
          out << "null";
        out << '}';
      }
      out << "],\"neighbor_plan_ids\":[";
      bool first = true;
      for (const auto &other : c.packages->plans)
        if (other.active && other.id != p.id &&
            package::influence(c, other).meets(area)) {
          if (!first)
            out << ',';
          first = false;
          out << other.id;
        }
      out << "],\"invalidation_reason\":";
      package::write_text(out, p.invalidation_reason);
      out << '}';
    }
  out << "],\"proposals\":[";
  if (c.packages)
    for (size_t i = 0; i < c.packages->proposals.size(); ++i) {
      const auto &q = c.packages->proposals[i];
      if (i)
        out << ',';
      auto p = std::find_if(c.packages->plans.begin(), c.packages->plans.end(),
                            [&](const auto &v) { return v.id == q.plan_id; });
      bool valid = p != c.packages->plans.end() && p->active && c.routing &&
                   c.routing->pose_digest == c.pose_digest() &&
                   c.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT &&
                   q.source_physical == c.digest() && c.repair_contract &&
                   q.certificate == c.repair_contract->digest &&
                   q.dependency == package::dependency(c, *p) &&
                   q.ownership == package::ownership(*p);
      out << "{\"token\":\"" << q.token << "\",\"plan_id\":" << q.plan_id
          << ",\"alternative\":" << q.alternative
          << ",\"transaction_current\":" << (valid ? "true" : "false")
          << ",\"precheck\":";
      package::write_text(out, q.precheck);
      out << ",\"label\":";
      package::write_text(out, p->alternatives[q.alternative].label);
      out << '}';
    }
  out << "],\"store_digest\":";
  if (c.packages)
    package::write_text(out, package::store_digest(*c.packages));
  else
    out << "null";
  out << ",\"electrical_demand_scope\":\"Exact declared widths/layers/vias and "
         "protected reference access; sizing and operating modes are not checked "
         "here. No electrical role inferred from net names.\"}";
  return out.str();
}
