// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Cluster and cell placement: a device together with the small parts that serve its pins.
//
// This file is not a standalone header. placement.cpp includes it inside the body of
// struct PlacementEngine, so everything here is a member of that class: it may use every field
// and method of the engine (legal, variants, owner_of, partners, candidate ...), and the engine's
// own methods call these (init_clusters, place_cluster, attach_cell, cluster_move). Do not
// include it anywhere else.
//
// A device and its owned passives form a cluster. Slots lie along each side of the owner's
// package, beyond a reserved gap (room for pin escapes plus one routing lane). A passive is
// turned so that its related pad faces the owner and takes the slot nearest the pin it serves,
// in a second row when the first is full. Members then move rigidly with their owner during
// annealing. Every slot pose passes legal() before it is kept, and a member that fits no slot
// falls back to ordinary legalization. Active only with options CLUSTER_PLACEMENT=1 and
// PASSIVE_LEVERS=1 (ownership comes from the latter).
//
// A cell is the authored form of the same idea: the board declares the exact position of each
// part in its owner's frame (option CELLS), and the owner with its cell is placed as one body.
//
// Parts, in order:
//   1. Data: ClusterMember, Cluster, settings and counters; owner_ring
//   2. Building clusters: init_clusters, cluster_owner, clusters_json, cluster_attached, member_pose
//   3. place_cluster: tries owner rotations (optional), then place_cluster_at
//   4. Cells: parse_cells, cells_json, has_slot ... cell_blocker, attach_cell, held_cells
//   5. place_cluster_at: slot generation, joint slot assignment, commit (one long function)
//   6. cluster_move: rigid move of an owner and its members during annealing
// ---- Part 1: data ----
struct ClusterMember {
  uint32_t part;
  pg::Point offset;       // owner-local (unrotated) offset of the member origin
  int32_t angle_delta = 0; // member angle minus owner angle, microdegrees
  bool attached = false;
  bool cell = false;       // attached at an authored cell slot (Board.cell)
};
struct Cluster {
  uint32_t owner;
  std::vector<ClusterMember> members;
};
std::vector<Cluster> clusters;
std::vector<int32_t> cluster_of; // part -> cluster index, or -1
bool clustering = false;
int64_t cluster_gap_nm = 600'000, cluster_channel_nm = 400'000, cluster_ring_nm = 1'500'000;
// During legalization, keep unrelated parts out of an owner's slot ring so its
// members can attach; the anneal then packs with the ordinary halos.
bool reserve_rings = false, ring_disabled = false;
// Reserved ring of one owner during legalization: room for its first row of authored passives
// (escape gap + the longest such member + a lane). A fixed 1.5 mm ring is too small for an owner
// with large passives: a neighbour settles inside the room they need and blocks every slot.
mutable std::vector<int64_t> owner_rings;
int64_t owner_ring(uint32_t owner) const {
  if (owner_rings.empty())
    owner_rings.assign(variants.size(), -1);
  auto &ring = owner_rings[owner];
  if (ring < 0) {
    ring = cluster_ring_nm;
    // Cell members are attached together with their owner (attach_cell), so the real cell is on the board
    // before anything else looks for a pose: only the members left to the slot solver need a reserve.
    if (!cells_parsed)
      const_cast<PlacementEngine *>(this)->parse_cells();
    bool open_members = false;
    for (const auto &m : clusters[size_t(cluster_of[owner])].members)
      open_members |= !has_slot(owner, m.part);
    if (!open_members)
      ring = 0;
    else if (!pcbdc::option("CLUSTER_RING_FIXED"))
      for (const auto &m : clusters[size_t(cluster_of[owner])].members)
        if (m.part < authored_partner.size() && authored_partner[m.part] && !has_slot(owner, m.part)) {
          const auto &b = current(m.part).bounds;
          const auto area = pg::Real(b.x2 - b.x1) * pg::Real(b.y2 - b.y1);
          if (area <= 12e12L) // inductors sit in the second row
            ring = std::max<int64_t>(ring, 1'000'000 + std::max<int64_t>(b.x2 - b.x1, b.y2 - b.y1) + 300'000);
        }
  }
  return ring;
}
bool cluster_owner_with_members(uint32_t i) const {
  return cluster_owner(i) && !clusters[size_t(cluster_of[i])].members.empty() && owner_ring(i) > 0;
}
uint32_t clusters_built = 0, cluster_members_total = 0, cluster_members_placed = 0,
         cluster_members_fallback = 0, cluster_fallback_no_slot = 0, cluster_fallback_illegal = 0,
         cluster_moves = 0, cluster_moves_accepted = 0, cluster_solver_runs = 0;
uint64_t cluster_solver_nodes = 0;
// Why the best-scored slot of a fallback member was illegal (first blocker).
uint32_t fb_board = 0, fb_exclusion = 0, fb_owner = 0, fb_sibling = 0, fb_other_member = 0, fb_other_part = 0, fb_pads = 0;
std::vector<std::string> fallback_examples;

// ---- Part 2: building clusters ----
// init_clusters() runs in the engine's constructor: it groups each owner with its small owned
// parts and records, per member, the owner pin it belongs to.
static int32_t wrap_angle(int64_t a) {
  a %= 360'000'000;
  if (a < 0)
    a += 360'000'000;
  return int32_t(a);
}
static bool cluster_env(const char *name) {
  const char *value = pcbdc::option(name);
  return value && *value && *value != '0';
}
void init_clusters() {
  cluster_of.assign(variants.size(), -1);
  clustering = cluster_env("CLUSTER_PLACEMENT") && !owner_of.empty();
  if (!clustering)
    return;
  {
    const auto &prof = layout_profile();
    cluster_gap_nm = prof.cluster_gap_nm;
    cluster_channel_nm = prof.cluster_channel_nm;
    cluster_ring_nm = prof.cluster_ring_nm;
  }
  if (const char *gap = pcbdc::option("CLUSTER_GAP_UM"))
    cluster_gap_nm = std::max<int64_t>(0, std::atoll(gap)) * 1000;
  if (const char *ring = pcbdc::option("CLUSTER_RING_UM"))
    cluster_ring_nm = std::max<int64_t>(0, std::atoll(ring)) * 1000;
  const auto d = candidate.db->design;
  std::map<uint32_t, std::vector<uint32_t>> members;
  for (uint32_t m = 0; m < variants.size(); ++m) {
    const auto owner = owner_of[m];
    if (owner == UINT32_MAX || owner_of[owner] != UINT32_MAX)
      continue; // no nested clusters: an owned owner keeps its members free
    const auto c = d->components()->Get(m);
    if (!cells_parsed)
      parse_cells();
    bool in_cell = false;
    for (const auto &slot : cell_slots)
      in_cell |= slot.part == m && slot.owner == owner;
    // A part with an authored cell slot is a member even without a pin partner (a second bulk capacitor on a shared rail).
    if (c->domain()->kind() != ir::DomainKind::Region || c->pad_count() > 4 ||
        (partners[m].empty() && !in_cell))
      continue;
    // Small bodies only: a 3-pin jack is owned by its driver but is not a
    // passive to tuck beside it.
    const auto &b = current(m).bounds;
    // A declared pin distance overrides the size limit (the inductor of a switching loop, about 14 mm2).
    const bool authored = (m < authored_partner.size() && authored_partner[m]) || in_cell;
    if (pg::Real(b.x2 - b.x1) * pg::Real(b.y2 - b.y1) > (authored ? 30e12L : 12e12L)) // 30 mm2: a 1812 fuse at its port
      continue;
    members[owner].push_back(m);
  }
  for (auto &[owner, list] : members) {
    Cluster cluster{owner, {}};
    cluster_of[owner] = int32_t(clusters.size());
    for (auto m : list) {
      cluster.members.push_back({m, {}, 0, false});
      cluster_of[m] = int32_t(clusters.size());
      ++cluster_members_total;
    }
    clusters.push_back(std::move(cluster));
    ++clusters_built;
  }
}
bool cluster_owner(uint32_t i) const {
  return clustering && cluster_of[i] >= 0 && clusters[size_t(cluster_of[i])].owner == i;
}
// The clusters as built from the design and options (before anything is attached), for callers that move an
// owner and must move its members with it: {"clusters":[{"owner":i,"members":[j,...]}]}.
std::string clusters_json() const {
  std::ostringstream out;
  out << "{\"clustering\":" << (clustering ? "true" : "false") << ",\"clusters\":[";
  for (size_t k = 0; k < clusters.size(); ++k) {
    out << (k ? "," : "") << "{\"owner\":" << clusters[k].owner << ",\"members\":[";
    for (size_t m = 0; m < clusters[k].members.size(); ++m)
      out << (m ? "," : "") << clusters[k].members[m].part;
    out << "]}";
  }
  out << "]}";
  return out.str();
}
bool cluster_attached(uint32_t i) const {
  if (!clustering || cluster_of[i] < 0)
    return false;
  const auto &cluster = clusters[size_t(cluster_of[i])];
  if (cluster.owner == i)
    return false;
  for (const auto &m : cluster.members)
    if (m.part == i)
      return m.attached;
  return false;
}
// World pose of a member for a given owner pose; false when the member's
// orientation domain cannot follow the owner's rotation.
bool member_pose(const ClusterMember &m, const pcbdc_pose &owner, pcbdc_pose &out) const {
  const auto offset = pg::rotate(m.offset, owner.angle_udeg);
  out = owner;
  out.x = (owner.x + std::llround(offset.x)) / 1000 * 1000;
  out.y = (owner.y + std::llround(offset.y)) / 1000 * 1000;
  out.angle_udeg = wrap_angle(int64_t(owner.angle_udeg) + m.angle_delta);
  out.bottom = candidate.pose(m.part).bottom;
  std::fill(std::begin(out.reserved), std::end(out.reserved), uint8_t(0));
  if (!candidate.db->variants[m.part].contains(out.angle_udeg))
    return false;
  const auto domain = candidate.db->design->components()->Get(m.part)->domain();
  if (domain->kind() == ir::DomainKind::Region) {
    auto a = domain->points()->Get(0), b = domain->points()->Get(1);
    if (out.x < a->x() || out.x > b->x() || out.y < a->y() || out.y > b->y())
      return false;
  }
  return true;
}
// ---- Part 3: place_cluster ----
// Place the members of a cluster around its (already placed) owner. Returns the
// number of members attached. Members that fit no slot stay unplaced.
// Rotation pre-pass (option CLUSTER_ROTATE=1): an owner that carries passives with declared pin
// distances is tried at each allowed rotation, the slot solver is run dry for each, and the cheapest
// is kept before the members are placed. Without it the owner keeps whatever rotation legalization
// gave it and its parts are arranged around that.
bool cluster_dry_run = false;
double cluster_dry_cost = 0;
uint32_t cluster_rotations_tried = 0, cluster_rotations_changed = 0;
uint32_t place_cluster(Cluster &cluster) {
  const char *rotate_env = pcbdc::option("CLUSTER_ROTATE");
  const char *solver_flag = pcbdc::option("CLUSTER_SOLVER");
  const auto rotations = candidate.db->design->components()->Get(cluster.owner)->domain()->rotations_udeg();
  bool limited = false;
  for (const auto &m : cluster.members)
    limited |= m.part < authored_partner.size() && authored_partner[m.part];
  if (rotate_env && std::atoi(rotate_env) != 0 && (!solver_flag || std::atoi(solver_flag) != 0) && limited &&
      rotations && rotations->size() > 1 && candidate.db->design->components()->Get(cluster.owner)->domain()->kind() == ir::DomainKind::Region) {
    const auto original = candidate.pose(cluster.owner);
    double best = 1e300;
    pcbdc_pose best_pose = original;
    for (auto angle : *rotations) {
      pcbdc_pose trial = original;
      trial.angle_udeg = angle;
      placed[cluster.owner] = 0;
      const bool fits = angle == original.angle_udeg || (candidate.db->variants[cluster.owner].contains(angle) && legal(cluster.owner, trial));
      if (fits)
        candidate.set(cluster.owner, trial);
      placed[cluster.owner] = 1;
      if (!fits)
        continue;
      cluster_dry_run = true;
      cluster_dry_cost = 1e300;
      place_cluster_at(cluster);
      cluster_dry_run = false;
      ++cluster_rotations_tried;
      // The original rotation wins ties; another must be better by more than 0.5 mm of cost.
      if (cluster_dry_cost < best - (angle == original.angle_udeg ? 0 : 500'000))
        best = cluster_dry_cost, best_pose = trial;
    }
    placed[cluster.owner] = 0;
    candidate.set(cluster.owner, best_pose);
    placed[cluster.owner] = 1;
    if (best_pose.angle_udeg != original.angle_udeg)
      ++cluster_rotations_changed;
  }
  return place_cluster_at(cluster);
}
// ---- Part 4: cells ----
// Authored cells (Board.cell -> option CELLS = "OWNER|PART|dx_nm|dy_nm|rot_deg;..."): a part with a declared
// position in its owner's frame. A cell is one rigid body: the legalizer accepts an owner pose only where
// every slot of its cell is legal and attaches the members right there (attach_cell, strict), so parts
// placed later meet the real cell; the cell then moves and rotates with its owner. Only when no pose of the
// owner's domain takes the whole cell is the owner placed alone; the slots that fit are attached, the rest
// are reported with their blocker (cell_refusals) and fall back to the slot solver.
struct CellSlot { uint32_t owner, part; int64_t dx, dy; int32_t rot_udeg; };
std::vector<CellSlot> cell_slots;
bool cells_parsed = false;
uint32_t cell_placed = 0, cell_refused = 0, cell_owner_poses_rejected = 0, cell_owners_split = 0;
std::vector<std::string> cell_refusals;
void parse_cells() {
  cells_parsed = true;
  const char *value = pcbdc::option("CELLS");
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
    if (field.size() != 5)
      continue;
    uint32_t owner = UINT32_MAX, part = UINT32_MAX;
    for (uint32_t i = 0; i < d->components()->size(); ++i) {
      if (d->components()->Get(i)->reference()->str() == field[0]) owner = i;
      if (d->components()->Get(i)->reference()->str() == field[1]) part = i;
    }
    if (owner != UINT32_MAX && part != UINT32_MAX)
      cell_slots.push_back({owner, part, std::atoll(field[2].c_str()), std::atoll(field[3].c_str()), int32_t(std::atoll(field[4].c_str()) * 1'000'000)});
  }
}
// Counts are summed over every legalization of the run (starts and retries); refusals are distinct texts.
std::string cells_json() const {
  std::ostringstream out;
  out << "{\"slots\":" << cell_slots.size() << ",\"attached\":" << cell_placed << ",\"refused\":" << cell_refused
      << ",\"owner_poses_rejected\":" << cell_owner_poses_rejected << ",\"owners_without_whole_cell\":" << cell_owners_split
      << ",\"refusals\":[";
  for (size_t k = 0; k < cell_refusals.size(); ++k)
    out << (k ? "," : "") << cell_refusals[k];
  out << "]}";
  return out.str();
}
bool has_slot(uint32_t owner, uint32_t part) const {
  if (!cells_parsed)
    const_cast<PlacementEngine *>(this)->parse_cells();
  for (const auto &slot : cell_slots)
    if (slot.owner == owner && slot.part == part)
      return true;
  return false;
}
bool has_cell(uint32_t owner) const {
  for (const auto &slot : cell_slots)
    if (slot.owner == owner)
      return true;
  return false;
}
// Attached at its cell slot (false for the owner itself).
bool cell_member(uint32_t i) const {
  if (!clustering || cluster_of[i] < 0)
    return false;
  const auto &cluster = clusters[size_t(cluster_of[i])];
  if (cluster.owner != i)
    for (const auto &m : cluster.members)
      if (m.part == i)
        return m.cell;
  return false;
}
// Owner and cell members of one cell: their mutual geometry is authored and no halo or margin applies to it.
bool same_cell(uint32_t a, uint32_t b) const {
  if (!clustering || cluster_of[a] < 0 || cluster_of[a] != cluster_of[b])
    return false;
  const auto owner = clusters[size_t(cluster_of[a])].owner;
  return (a == owner || cell_member(a)) && (b == owner || cell_member(b));
}
// A cell member whose owner has a fixed pose: authored absolute geometry, not subject to slot reserves.
bool fixed_cell_member(uint32_t i) const {
  return cell_member(i) && candidate.db->design->components()->Get(clusters[size_t(cluster_of[i])].owner)->domain()->kind() == ir::DomainKind::Fixed;
}
std::string cell_blocker(uint32_t part, const pcbdc_pose &pose) {
  const auto d = candidate.db->design;
  if (!candidate.db->variants[part].contains(pose.angle_udeg))
    return "rotation outside its domain";
  const auto dom = d->components()->Get(part)->domain();
  if (dom->kind() == ir::DomainKind::Region) {
    auto a = dom->points()->Get(0), b = dom->points()->Get(1);
    if (pose.x < a->x() || pose.x > b->x() || pose.y < a->y() || pose.y > b->y())
      return "outside its placement region";
  }
  const auto &shape = variants[part].at(pose.angle_udeg);
  for (uint32_t j = 0; j < placed.size(); ++j)
    if (placed[j] && j != part && candidate.pose(j).bottom == pose.bottom && !overlaps.contains(pair(part, j)) &&
        shapes_overlap(shape, pose, current(j), candidate.pose(j), pair_margin(part, j)))
      return "courtyard or reserve of " + d->components()->Get(j)->reference()->str();
  return "board edge, cutout, exclusion or pad clearance";
}
// Attach the cell members of an owner at its current pose. strict: all free slots or none (returns the
// number refused and leaves nothing attached when that is not zero). Otherwise attaches what fits and
// records why the rest did not.
uint32_t attach_cell(Cluster &cluster, bool strict) {
  if (!cells_parsed)
    parse_cells();
  const auto d = candidate.db->design;
  const auto owner_pose = candidate.pose(cluster.owner);
  std::vector<ClusterMember *> done;
  uint32_t refused = 0;
  for (const auto &slot : cell_slots) {
    if (slot.owner != cluster.owner || (strict && refused))
      continue;
    for (auto &member : cluster.members) {
      if (member.part != slot.part || placed[member.part])
        continue;
      const auto turned = pg::rotate(pg::Point{pg::Real(slot.dx), pg::Real(slot.dy)}, owner_pose.angle_udeg);
      pcbdc_pose pose = owner_pose;
      pose.x = (owner_pose.x + std::llround(turned.x)) / 1000 * 1000;
      pose.y = (owner_pose.y + std::llround(turned.y)) / 1000 * 1000;
      pose.angle_udeg = wrap_angle(int64_t(owner_pose.angle_udeg) + slot.rot_udeg);
      pose.bottom = candidate.pose(member.part).bottom;
      std::fill(std::begin(pose.reserved), std::end(pose.reserved), uint8_t(0));
      const auto dom = d->components()->Get(member.part)->domain();
      bool ok = candidate.db->variants[member.part].contains(pose.angle_udeg);
      if (ok && dom->kind() == ir::DomainKind::Region) {
        auto a = dom->points()->Get(0), b = dom->points()->Get(1);
        ok = pose.x >= a->x() && pose.x <= b->x() && pose.y >= a->y() && pose.y <= b->y();
      }
      member.cell = true; // authored geometry: no margin to the owner or to cell siblings while testing
      ok = ok && legal(member.part, pose);
      if (!ok) {
        ++refused;
        if (!strict) {
          ++cell_refused;
          if (cell_refusals.size() < 16) {
            const auto text = "\"" + d->components()->Get(member.part)->reference()->str() + " @ " + d->components()->Get(cluster.owner)->reference()->str() +
                              ": " + cell_blocker(member.part, pose) + "\"";
            if (std::find(cell_refusals.begin(), cell_refusals.end(), text) == cell_refusals.end())
              cell_refusals.push_back(text);
          }
        }
        member.cell = false;
        continue;
      }
      candidate.set(member.part, pose);
      placed[member.part] = 1;
      const pg::Point delta{pg::Real(pose.x - owner_pose.x), pg::Real(pose.y - owner_pose.y)};
      member.offset = pg::rotate(delta, -pg::Real(owner_pose.angle_udeg));
      member.angle_delta = wrap_angle(int64_t(pose.angle_udeg) - owner_pose.angle_udeg);
      member.attached = true;
      done.push_back(&member);
    }
  }
  if (strict && refused) {
    for (auto member : done) {
      placed[member->part] = 0;
      member->attached = member->cell = false;
    }
    return refused;
  }
  cell_placed += uint32_t(done.size());
  cluster_members_placed += uint32_t(done.size());
  return refused;
}
// Scoped re-placement: a held member that stands at its cell slot beside its held owner is still that
// cell (attached, authored geometry), as it was when the placement it comes from was made.
void held_cells() {
  if (!cells_parsed)
    parse_cells();
  for (auto &cluster : clusters) {
    if (!pinned(cluster.owner))
      continue;
    const auto owner_pose = candidate.pose(cluster.owner);
    for (const auto &slot : cell_slots) {
      if (slot.owner != cluster.owner)
        continue;
      for (auto &member : cluster.members) {
        if (member.part != slot.part || !pinned(member.part))
          continue;
        const auto turned = pg::rotate(pg::Point{pg::Real(slot.dx), pg::Real(slot.dy)}, owner_pose.angle_udeg);
        const auto pose = candidate.pose(member.part);
        if (std::llabs(pose.x - (owner_pose.x + std::llround(turned.x))) > 2000 || std::llabs(pose.y - (owner_pose.y + std::llround(turned.y))) > 2000)
          continue;
        const pg::Point delta{pg::Real(pose.x - owner_pose.x), pg::Real(pose.y - owner_pose.y)};
        member.offset = pg::rotate(delta, -pg::Real(owner_pose.angle_udeg));
        member.angle_delta = wrap_angle(int64_t(pose.angle_udeg) - owner_pose.angle_udeg);
        member.attached = member.cell = true;
      }
    }
  }
}
// ---- Part 5: place_cluster_at ----
// Places the members of one cluster around the owner at its current pose. One long function in
// these steps: (a) pick up cell slots; (b) measure the owner's sides and the gap to keep;
// (c) order the members, decouplers first; (d) for each member generate slot poses on every side
// and row and score them; (e) with the slot solver, choose one slot per member jointly;
// (f) commit each member at its best legal slot and record why the best slot failed otherwise.
// Returns the number of members attached (in a dry run, only cluster_dry_cost is set).
uint32_t place_cluster_at(Cluster &cluster) {
  // (a) Cells are attached with their owner by the legalizer; this picks up slots that were refused then.
  if (!cluster_dry_run)
    attach_cell(cluster, false);
  const auto d = candidate.db->design;
  const auto owner_pose = candidate.pose(cluster.owner);
  const auto &oshape = current(cluster.owner);
  const pg::Real ox1 = pg::Real(owner_pose.x) + oshape.bounds.x1, ox2 = pg::Real(owner_pose.x) + oshape.bounds.x2,
                 oy1 = pg::Real(owner_pose.y) + oshape.bounds.y1, oy2 = pg::Real(owner_pose.y) + oshape.bounds.y2;
  struct Side {
    pg::Point n, t;
    pg::Real edge, lo, hi;
    std::array<std::vector<std::pair<pg::Real, pg::Real>>, 2> taken;
    pg::Real row0_outer = 0; // deepest member placed in row 0 (from the edge)
    std::array<int32_t, 2> row_angle{-1, -1}; // first attached member's angle per row
  };
  std::array<Side, 4> sides{{{{1, 0}, {0, 1}, ox2, oy1, oy2, {}},
                             {{-1, 0}, {0, 1}, ox1, oy1, oy2, {}},
                             {{0, 1}, {1, 0}, oy2, ox1, ox2, {}},
                             {{0, -1}, {1, 0}, oy1, ox1, ox2, {}}}};
  // (b) Sides of the owner and the gap to keep.
  // (pin tangent, slot tangent) of attached members per side: a later member whose
  // pin order and slot order disagree with one of these would have to cross it.
  std::array<std::vector<std::pair<pg::Real, pg::Real>>, 4> side_order;
  // Fine-pitch owners need more escape room than the default gap: scale like
  // the anneal's escape halo (0.4 mm x clamp(1.27 mm / perimeter pitch, 1, 4)).
  pg::Real gap = pg::Real(cluster_gap_nm);
  {
    const auto oc = d->components()->Get(cluster.owner);
    if (oc->pad_count() >= 8) {
      double lo_x = 1e18, lo_y = 1e18, hi_x = -1e18, hi_y = -1e18;
      for (uint32_t p = oc->first_pad(); p < oc->first_pad() + oc->pad_count(); ++p) {
        const auto pad = d->pads()->Get(p);
        lo_x = std::min(lo_x, double(pad->local()->x())), hi_x = std::max(hi_x, double(pad->local()->x()));
        lo_y = std::min(lo_y, double(pad->local()->y())), hi_y = std::max(hi_y, double(pad->local()->y()));
      }
      const double perimeter = 2 * ((hi_x - lo_x) + (hi_y - lo_y));
      if (perimeter > 0) {
        const double pitch = perimeter / oc->pad_count();
        gap = std::max(gap, pg::Real(400'000.0 * std::clamp(1'270'000.0 / pitch, 1.0, 4.0)));
      }
    }
  }
  // A declared fanout (placement halo) owns the ring zone around its package:
  // attached passives start beyond it, or they block the escape vias.
  if (cluster.owner < extra_halo.size())
    gap = std::max(gap, extra_halo[cluster.owner]);
  const pg::Real channel = pg::Real(cluster_channel_nm);
  // Layout profile options: one slot pitch per cluster (largest member), rows anchored to
  // the side centre, optional brick stagger, optional shared orientation.
  const auto &prof = layout_profile();
  // Size rank: the smallest member's courtyard area; members at least twice
  // that are "large" and prefer the second row (bulk caps, ferrites).
  pg::Real min_area = 0;
  for (const auto &mem : cluster.members) {
    const auto &b = current(mem.part).bounds;
    const pg::Real area = pg::Real(b.x2 - b.x1) * pg::Real(b.y2 - b.y1);
    min_area = min_area == 0 ? area : std::min(min_area, area);
  }
  const pg::Real perpendicular_penalty = pg::Real(prof.factor(prof.w_perpendicular) * 1'000'000);
  const pg::Real rank_penalty = pg::Real(prof.factor(prof.w_rank) * 1'500'000);
  const pg::Real orientation_penalty = pg::Real(prof.orientation_penalty_nm + prof.factor(prof.w_orientation) * 500'000);
  pg::Real uniform_length = 0;
  if (prof.cluster_uniform_pitch)
    for (const auto &mem : cluster.members)
      for (auto angle : *d->components()->Get(mem.part)->domain()->rotations_udeg()) {
        const auto &sh = variants[mem.part].at(angle);
        uniform_length = std::max({uniform_length, pg::Real(sh.bounds.x2 - sh.bounds.x1) / 2,
                                   pg::Real(sh.bounds.y2 - sh.bounds.y1) / 2});
      }
  // (c) Order of the members: decouplers first (they must be nearest), then by relationship weight.
  std::vector<std::pair<double, size_t>> order;
  for (size_t k = 0; k < cluster.members.size(); ++k) {
    const auto &m = cluster.members[k];
    double rank = 1;
    if (auto list = d->relationships())
      for (auto r : *list)
        if (r->b() && ((r->a()->component() == int32_t(m.part) &&
                        r->b()->component() == int32_t(cluster.owner)) ||
                       (r->b()->component() == int32_t(m.part) &&
                        r->a()->component() == int32_t(cluster.owner)))) {
          // Either endpoint order (Board.decouple() relates IC pin -> capacitor).
          // Heavier decouplers (tighter limits) choose their slot first.
          rank = std::min(rank, pcbdc::option("DECOUPLE_ORDER_OLD") && r->a()->component() != int32_t(m.part) ? 1.0 // option DECOUPLE_ORDER_OLD: rank only by relationships that start at the member
                             : r->kind()->str() == "current_loop" ? -0.9 // loop inductor: after the decouplers (it is 4.6 mm wide and took the whole pin side when first)
                             : r->kind()->str() == "decouples" ? -1.0 - r->weight() / 1000
                                                                : .5 - std::min(.4, r->weight() / 100));
        }
    order.push_back({rank, k});
  }
  std::stable_sort(order.begin(), order.end());
  // (d, e) Joint slot assignment (option CLUSTER_SOLVER, on unless set to 0). A greedy choice lets
  // the first member take the slot the next one needs: when several capacitors share one short pin
  // side, the loser ends up many millimetres away. Pass 0 collects each member's best legal slots with no
  // sibling placed; a bounded branch-and-bound then picks one slot per member, minimising the
  // weighted pad-to-pin distances with no two chosen slots overlapping; pass 1 commits that
  // choice through the ordinary path (anything the solver left out falls back to greedy).
  struct Candidate {
    pcbdc_pose pose;
    pg::Real score, distance;
    int side, row;
    pg::Real t0, t1;
    pg::Point pad; // world position of the member's related pad in this slot
  };
  std::vector<pg::Point> pin_of(cluster.members.size()); // the owner pin each member belongs to
  std::vector<uint8_t> linked(cluster.members.size(), 1);  // member has a real pin-to-pad link
  // True when the straight link pin -> pad passes through the body (courtyard box + 0.1 mm) of another part.
  auto link_blocked = [&](pg::Point a, pg::Point b, uint32_t part, const pcbdc_pose &pose) {
    const auto &box = variants[part].at(pose.angle_udeg).bounds;
    const pg::Real x1 = pg::Real(box.x1 + pose.x) - 100'000, x2 = pg::Real(box.x2 + pose.x) + 100'000,
                   y1 = pg::Real(box.y1 + pose.y) - 100'000, y2 = pg::Real(box.y2 + pose.y) + 100'000;
    pg::Real t0 = 0, t1 = 1;
    const pg::Real dx = b.x - a.x, dy = b.y - a.y;
    const pg::Real ps[4] = {-dx, dx, -dy, dy}, qs[4] = {a.x - x1, x2 - a.x, a.y - y1, y2 - a.y};
    for (int e = 0; e < 4; ++e) {
      if (ps[e] == 0) {
        if (qs[e] < 0)
          return false;
      } else {
        const pg::Real r = qs[e] / ps[e];
        if (ps[e] < 0)
          t0 = std::max(t0, r);
        else
          t1 = std::min(t1, r);
      }
    }
    return t0 <= t1;
  };
  const char *solver_env = pcbdc::option("CLUSTER_SOLVER");
  const bool solver = !solver_env || std::atoi(solver_env) != 0;
  const bool solver_off = !solver;
  const bool corner_overhang = pcbdc::option("CLUSTER_OVERHANG") != nullptr; // opt-in with the rotation pre-pass
  std::vector<std::vector<Candidate>> candidates(cluster.members.size());
  std::vector<int> chosen(cluster.members.size(), -1);
  std::vector<double> pull(cluster.members.size(), 1.0); // distance multiplier: tighter limit, heavier
  // Authored pin distances carry weight = 120 / limit mm (Board.pin_proximity): the limit itself is the hinge.
  std::vector<double> limit_nm(cluster.members.size(), 0.0);
  for (size_t k = 0; k < cluster.members.size(); ++k)
    if (auto list = d->relationships())
      for (auto r : *list)
        if (r->b() && ((r->a()->component() == int32_t(cluster.members[k].part) && r->b()->component() == int32_t(cluster.owner)) ||
                       (r->b()->component() == int32_t(cluster.members[k].part) && r->a()->component() == int32_t(cluster.owner))))
        {
          pull[k] = std::max(pull[k], double(r->weight()) / 10);
          if (r->rule() && r->rule()->str() == "authored" && r->weight() > 0) {
            const double limit = 120e6 / double(r->weight());
            limit_nm[k] = limit_nm[k] == 0 ? limit : std::min(limit_nm[k], limit);
          }
        }
  uint32_t attached = 0;
  for (int pass = solver ? 0 : 1; pass < 2; ++pass) {
  if (pass == 1 && solver) {
    // Members in order (heaviest first), candidates in score order: the first leaf is the greedy result.
    // Members with a declared distance limit are solved first, on their own, and then held fixed
    // while the rest are fitted around them: a depth-first search over all members of a large
    // cluster spends its whole budget rearranging unimportant parts and never revisits the early
    // choice that pushed an important part to the second row.
    std::vector<size_t> ks;
    for (auto [rank, k] : order)
      if (!candidates[k].empty() && limit_nm[k] > 0)
        ks.push_back(k);
    const size_t limited = ks.size();
    for (auto [rank, k] : order)
      if (!candidates[k].empty() && limit_nm[k] <= 0)
        ks.push_back(k);
    std::vector<int> forced(ks.size(), -2); // -2: free; otherwise the only pick allowed
    auto cost = [&](size_t k, const Candidate &c) {
      const double over = limit_nm[k] > 0 ? std::max(0.0, double(c.distance) - 0.92 * limit_nm[k]) : 0;
      return double(c.score) + (pull[k] - 1) * double(c.distance) + (over > 0 ? 4e6 + 20 * over : 0);
    };
    auto skip = [&](size_t k) { return pull[k] * 15e6 + 5e6; };
    std::vector<double> floor_after(ks.size() + 1, 0);
    for (size_t i = ks.size(); i-- > 0;) {
      double best = skip(ks[i]);
      for (const auto &c : candidates[ks[i]])
        best = std::min(best, cost(ks[i], c));
      floor_after[i] = floor_after[i + 1] + best;
    }
    std::vector<int> pick(ks.size(), -1), best_pick;
    double best_total = 1e300;
    uint64_t nodes = 0;
    auto clash_test = [&](size_t i, int ci, size_t j, int cj) {

      const auto ma = cluster.members[ks[i]].part, mb = cluster.members[ks[j]].part;
      const auto &a = candidates[ks[i]][size_t(ci)], &b = candidates[ks[j]][size_t(cj)];
      if (shapes_overlap(variants[ma].at(a.pose.angle_udeg), a.pose, variants[mb].at(b.pose.angle_udeg), b.pose, pair_margin(ma, mb)))
        return true;
      // Neither part may sit across the other's pin-to-pad link: packed at courtyard contact, a
      // capacitor in front of its neighbour's pin walls that pin in and it cannot be routed.
      if ((linked[ks[i]] && link_blocked(pin_of[ks[i]], a.pad, mb, b.pose)) || (linked[ks[j]] && link_blocked(pin_of[ks[j]], b.pad, ma, a.pose)))
        return true;
      if (!linked[ks[i]] || !linked[ks[j]])
        return false;
      // Nor may two links cross (a capacitor on the far side of a pin group runs its link in front
      // of those pins and takes the first row from the part that needs it). Links from one shared pin
      // are exempt.
      const auto p1 = pin_of[ks[i]], q1 = a.pad, p2 = pin_of[ks[j]], q2 = b.pad;
      if (std::abs(p1.x - p2.x) + std::abs(p1.y - p2.y) < 1000)
        return false;
      // A link running over another member's pin (along the pin row) blocks it just the same.
      auto near_link = [](pg::Point p, pg::Point u, pg::Point v) {
        const pg::Real dx = v.x - u.x, dy = v.y - u.y, len = dx * dx + dy * dy;
        const pg::Real t = len > 0 ? std::clamp(((p.x - u.x) * dx + (p.y - u.y) * dy) / len, pg::Real(0), pg::Real(1)) : pg::Real(0);
        return std::hypot(p.x - u.x - t * dx, p.y - u.y - t * dy) < 350'000;
      };
      if (near_link(p2, p1, q1) || near_link(p1, p2, q2))
        return true;
      auto turn = [](pg::Point o, pg::Point u, pg::Point v) { return (u.x - o.x) * (v.y - o.y) - (u.y - o.y) * (v.x - o.x); };
      const auto d1 = turn(p2, q2, p1), d2 = turn(p2, q2, q1), d3 = turn(p1, q1, p2), d4 = turn(p1, q1, q2);
      return ((d1 > 0) != (d2 > 0)) && ((d3 > 0) != (d4 > 0));
    };
    size_t depth = limited;
    uint64_t budget = 1'500'000;
    std::unordered_map<uint64_t, uint8_t> clash_memo; // pair tests repeat constantly in the search
    auto clash = [&](size_t i, int ci, size_t j, int cj) {
      const uint64_t key = (uint64_t(i) << 48) | (uint64_t(uint16_t(ci)) << 32) | (uint64_t(j) << 16) | uint64_t(uint16_t(cj));
      if (auto hit = clash_memo.find(key); hit != clash_memo.end())
        return bool(hit->second);
      const bool result = clash_test(i, ci, j, cj);
      clash_memo.emplace(key, uint8_t(result));
      return result;
    };
    (void)clash;
    auto search = [&](auto &&self, size_t i, double total) -> void {
      if (total + (floor_after[i] - floor_after[depth]) >= best_total || ++nodes > budget)
        return;
      if (i == depth) {
        best_total = total, best_pick = pick;
        return;
      }
      if (forced[i] != -2) {
        pick[i] = forced[i];
        self(self, i + 1, total + (forced[i] >= 0 ? cost(ks[i], candidates[ks[i]][size_t(forced[i])]) : skip(ks[i])));
        return;
      }
      for (int c = 0; c < int(candidates[ks[i]].size()); ++c) {
        bool free = true;
        for (size_t j = 0; j < i && free; ++j)
          free = pick[j] < 0 || !clash(i, c, j, pick[j]);
        if (!free)
          continue;
        pick[i] = c;
        self(self, i + 1, total + cost(ks[i], candidates[ks[i]][size_t(c)]));
      }
      pick[i] = -1;
      self(self, i + 1, total + skip(ks[i]));
    };
    search(search, 0, 0);
    if (limited < ks.size()) {
      for (size_t i = 0; i < limited && i < best_pick.size(); ++i)
        forced[i] = best_pick[i];
      depth = ks.size(), budget = nodes + 300'000, best_total = 1e300;
      std::fill(pick.begin(), pick.end(), -1);
      search(search, 0, 0);
    }
    for (size_t i = 0; i < best_pick.size(); ++i)
      chosen[ks[i]] = best_pick[i];
    if (const char *who = pcbdc::option("CLUSTER_TRACE"); who && d->components()->Get(cluster.owner)->reference()->str() == who) {
      std::fprintf(stderr, "cluster-solver %s nodes=%llu total=%.1f\n", who, (unsigned long long)nodes, best_total / 1e6);
      for (size_t i = 0; i < ks.size(); ++i) {
        const auto ref = d->components()->Get(cluster.members[ks[i]].part)->reference()->c_str();
        if (i < best_pick.size() && best_pick[i] >= 0) {
          const auto &c = candidates[ks[i]][size_t(best_pick[i])];
          std::fprintf(stderr, "  %-14s pull=%.1f cands=%zu pick#%d side=%d row=%d angle=%d d=(%.2f,%.2f) pin-distance=%.2f score=%.2f\n", ref, pull[ks[i]],
                       candidates[ks[i]].size(), best_pick[i], c.side, c.row, int(c.pose.angle_udeg / 1000000), double(c.pose.x - owner_pose.x) / 1e6,
                       double(c.pose.y - owner_pose.y) / 1e6, double(c.distance) / 1e6, double(c.score) / 1e6);
        } else
          std::fprintf(stderr, "  %-14s pull=%.1f cands=%zu SKIPPED (best alone: distance %.2f)\n", ref, pull[ks[i]], candidates[ks[i]].size(),
                       double(candidates[ks[i]][0].distance) / 1e6);
      }
    }
    cluster_solver_nodes += nodes;
    ++cluster_solver_runs;
    if (cluster_dry_run) {
      cluster_dry_cost = best_total;
      for (size_t k = 0; k < cluster.members.size(); ++k)
        if (candidates[k].empty() && !placed[cluster.members[k].part])
          cluster_dry_cost += skip(k); // a member with no legal slot at this rotation
      return 0;
    }
  }
  for (auto [rank, k] : order) {
    auto &member = cluster.members[k];
    if (!member.cell)
      member.attached = false;
    const auto m = member.part;
    if (placed[m] || partners[m].empty())
      continue; // no partner: only a cell slot can place it here; otherwise ordinary legalization does
    const Partner *partner = nullptr;
    for (const auto &p : partners[m])
      if (p.other == cluster.owner) {
        partner = &p;
        break;
      }
    if (!partner)
      partner = &partners[m].front();
    pg::Point anchor{};
    for (auto pad : partner->pads) {
      auto at = candidate.pad(pad);
      anchor.x += at.x;
      anchor.y += at.y;
    }
    anchor.x /= partner->pads.size();
    anchor.y /= partner->pads.size();
    const auto component = d->components()->Get(m);
    struct Proposal {
      pcbdc_pose pose;
      pg::Real score;
      int side, row;
      pg::Real t0, t1, distance;
      pg::Point pad;
    };
    std::vector<Proposal> proposals;
    for (int s = 0; s < 4; ++s) {
      const auto &side = sides[size_t(s)];
      // Distance of the anchor to this side's edge line (anchors sit on the
      // owner's pads, so the nearest side is the one the pin faces).
      // side.edge is a coordinate, so coordinates are compared. Projecting on the normal instead
      // negates the anchor on the -x/-y sides, which then never rank first.
      const pg::Real along_n = side.n.x != 0 ? anchor.x : anchor.y;
      const pg::Real side_rank = std::abs(along_n - side.edge);
      const pg::Real anchor_t = anchor.x * side.t.x + anchor.y * side.t.y;
      for (auto angle : *component->domain()->rotations_udeg()) {
        const auto &shape = variants[m].at(angle);
        const pg::Real hx = pg::Real(shape.bounds.x2 - shape.bounds.x1) / 2,
                       hy = pg::Real(shape.bounds.y2 - shape.bounds.y1) / 2;
        const pg::Point body_center{pg::Real(shape.bounds.x1 + shape.bounds.x2) / 2,
                                    pg::Real(shape.bounds.y1 + shape.bounds.y2) / 2};
        const pg::Real depth = std::abs(side.n.x) * hx + std::abs(side.n.y) * hy;
        const pg::Real length = std::abs(side.t.x) * hx + std::abs(side.t.y) * hy;
        // Perpendicular: the long axis runs along the side normal (one pad
        // toward the pin, the other outward), as on hand-laid boards.
        const bool perpendicular = hx == hy || ((hx > hy) == (side.n.x != 0));
        const bool large = min_area > 0 && pg::Real(shape.bounds.x2 - shape.bounds.x1) * pg::Real(shape.bounds.y2 - shape.bounds.y1) >= 2 * min_area;
        // Related pad offset at this angle, relative to the part origin.
        pg::Point pad_local{};
        for (auto pad : partner->own) {
          auto l = candidate.db->variants[m].at(angle)->local[pad - component->first_pad()];
          pad_local.x += l.x;
          pad_local.y += l.y;
        }
        pad_local.x /= partner->own.size();
        pad_local.y /= partner->own.size();
        for (int row = 0; row < 2; ++row) {
          // Row 1 sits behind the deepest member actually placed in row 0.
          const pg::Real offset = row == 0 ? gap + depth
                                           : std::max(gap + 2 * depth, side.row0_outer) + channel + depth;
          const pg::Real center_along_n = side.edge + (side.n.x + side.n.y) * offset;
          // With a uniform pitch (layout profile), the centre-anchored row is offered first and the
          // member's own pin-anchored slots as a penalised fallback, so rows
          // stay regular without losing attachments when the uniform pitch
          // does not fit.
          for (int mode = 0; mode < (prof.cluster_uniform_pitch ? 2 : 1); ++mode) {
          const bool uniform = prof.cluster_uniform_pitch && mode == 0;
          const pg::Real pitch = uniform ? 2 * uniform_length + channel : 2 * length + channel;
          const bool long_side = (side.hi - side.lo) >= 2 * pitch;
          const pg::Real origin_t = uniform
                                        ? (side.lo + side.hi) / 2 + ((prof.cluster_stagger && row == 1) ? pitch / 2 : 0)
                                        : anchor_t;
          const int base_step = uniform ? int(std::llround(double((anchor_t - origin_t) / pitch))) : 0;
          const pg::Real mode_penalty = (prof.cluster_uniform_pitch && !uniform) ? pg::Real(500'000) : 0;
          // Pin-anchored slots step by 0.5 mm, not by a whole part pitch: three capacitors of 2.0, 1.5 and
          // 0.9 mm fit a 4.5 mm pin side only when they can shift by less than their own width.
          const pg::Real stride = uniform || solver_off ? pitch : std::min(pitch, pg::Real(500'000));
          const int reach = uniform || solver_off ? 6 : std::min(24, int(std::ceil(double(6 * pitch / stride))));
          for (int k = -reach; k <= reach; ++k) {
            const int step = base_step + k;
            const pg::Real t = origin_t + step * stride;
            // Stay within the side on long sides so rows on adjacent sides do
            // not collide at the corner; short sides may overhang.
            // The solver checks slots against each other geometrically, so a part may overhang a corner
            // (a part longer than the side has no first-row slot within reach of pins at the end of
            // that side otherwise). The greedy path keeps rows inside long sides.
            if (long_side && (solver_off || !corner_overhang) ? (t < side.lo + length || t > side.hi - length)
                                        : (t < side.lo - length || t > side.hi + length))
              continue;
            const pg::Point center{side.n.x != 0 ? center_along_n : t, side.n.y != 0 ? center_along_n : t};
            pcbdc_pose pose{snap_nm(std::llround(center.x - body_center.x), prof.grid_nm),
                         snap_nm(std::llround(center.y - body_center.y), prof.grid_nm), angle,
                         candidate.pose(m).bottom, {0, 0, 0}};
            const pg::Point pad_world{pg::Real(pose.x) + pad_local.x, pg::Real(pose.y) + pad_local.y};
            const pg::Real distance = std::hypot(pad_world.x - anchor.x, pad_world.y - anchor.y);
            // Score: pad-to-pin distance, plus a penalty for the wrong side,
            // the second row and for not facing the pin.
            const pg::Real facing = (pad_local.x * side.n.x + pad_local.y * side.n.y); // negative = pad toward owner
            pg::Real crossing = 0;
            for (auto [pin_t, slot_t] : side_order[size_t(s)])
              if ((anchor_t - pin_t) * (t - slot_t) < 0)
                crossing += 1'500'000;
            const pg::Real score = distance + side_rank + crossing + row * pg::Real(prof.row_penalty_nm) + (facing > 0 ? 3'000'000 : 0) +
                                   std::abs(pg::Real(k)) * (stride / pitch) * pg::Real(prof.step_penalty_nm) + mode_penalty +
                                   (perpendicular ? 0 : perpendicular_penalty) +
                                   ((large && row == 0) ? rank_penalty : 0) +
                                   ((side.row_angle[size_t(row)] >= 0 && side.row_angle[size_t(row)] != angle)
                                        ? orientation_penalty : 0);
            proposals.push_back({pose, score, s, row, t - length, t + length, distance, pad_world});
          }
          }
        }
      }
    }
    std::stable_sort(proposals.begin(), proposals.end(),
                     [](const Proposal &a, const Proposal &b) { return a.score < b.score; });
    if (pass == 0) {
      pin_of[k] = anchor;
      // An anchor averaged over owner pins on different sides (a feedback divider tied to FB and VOUT)
      // is a point inside the package, not a pin: no link rules for that member.
      for (auto pa : partner->pads)
        for (auto pb : partner->pads) {
          const auto a = candidate.pad(pa), b = candidate.pad(pb);
          if (std::hypot(double(a.x - b.x), double(a.y - b.y)) > 800'000 && pcbdc::option("CLUSTER_LINK_EXEMPT")) // option CLUSTER_LINK_EXEMPT: a member anchored on owner pins more than 0.8 mm apart gets no link rules
            linked[k] = 0;
        }
      // Collect this member's best slots that are legal against everything already placed
      // (no sibling of this cluster is placed yet); nothing is committed in this pass.
      size_t looked = 0;
      for (const auto &p : proposals) {
        if (candidates[k].size() >= 40 || ++looked > 600)
          break;
        // Spread the choices: at most six per side and row, none within 0.3 mm of a better one
        // (many slots around one spot leave a member no alternative once a heavier one takes it).
        int same = 0;
        bool twin = false;
        for (const auto &c : candidates[k])
          if (c.side == p.side && c.row == p.row) {
            ++same;
            twin |= std::abs(c.pose.x - p.pose.x) + std::abs(c.pose.y - p.pose.y) < 300'000;
          }
        if (twin || same >= 9)
          continue;
        const auto domain = component->domain();
        if (domain->kind() == ir::DomainKind::Region) {
          auto a = domain->points()->Get(0), b = domain->points()->Get(1);
          if (p.pose.x < a->x() || p.pose.x > b->x() || p.pose.y < a->y() || p.pose.y > b->y())
            continue;
        }
        if (!legal(m, p.pose))
          continue;
        candidates[k].push_back({p.pose, p.score, p.distance, p.side, p.row, p.t0, p.t1, p.pad});
      }
      continue;
    }
    if (solver && chosen[k] >= 0) {
      const auto &c = candidates[k][size_t(chosen[k])];
      proposals.insert(proposals.begin(), Proposal{c.pose, c.score - 1, c.side, c.row, c.t0, c.t1, c.distance, c.pad});
    }
    bool done = false;
    size_t tested = 0;
    // (f) Commit. Legality is the expensive part (every placed part); the 160 best-scored
    // proposals cover all four sides and both rows within the time of one start.
    // A uniform pitch doubles the proposal set (uniform rows plus pin-anchored
    // fallbacks), so twice as many are tested before giving up.
    const size_t proposal_cap = prof.cluster_uniform_pitch ? 320 : 160;
    // option CLUSTER_TRACE=REF: why each of the best slots of one member was refused.
    const char *trace_ref = pcbdc::option("CLUSTER_TRACE");
    const bool trace = trace_ref && component->reference()->str() == trace_ref;
    auto note = [&](const Proposal &p, const char *why, uint32_t blocker = UINT32_MAX) {
      if (trace && tested <= 24)
        std::fprintf(stderr, "cluster-trace %s #%zu side=%d row=%d angle=%d d=(%.2f,%.2f) score=%.2f: %s %s\n", trace_ref, tested,
                     p.side, p.row, int(p.pose.angle_udeg / 1000000), double(p.pose.x - owner_pose.x) / 1e6,
                     double(p.pose.y - owner_pose.y) / 1e6, double(p.score) / 1e6, why,
                     blocker == UINT32_MAX ? "" : d->components()->Get(blocker)->reference()->c_str());
    };
    if (trace)
      std::fprintf(stderr, "cluster-trace %s owner=%s at (%.2f,%.2f) gap=%.2f proposals=%zu anchor=(%.2f,%.2f)\n", trace_ref,
                   d->components()->Get(cluster.owner)->reference()->c_str(), double(owner_pose.x) / 1e6, double(owner_pose.y) / 1e6,
                   double(gap) / 1e6, proposals.size(), double(anchor.x - owner_pose.x) / 1e6, double(anchor.y - owner_pose.y) / 1e6);
    for (const auto &p : proposals) {
      if (++tested > proposal_cap)
        break;
      if ((tested & 15) == 0)
        clock();
      auto &taken = sides[size_t(p.side)].taken[size_t(p.row)];
      bool overlaps = false;
      for (auto [lo, hi] : taken)
        overlaps |= p.t0 < hi && lo < p.t1;
      if (overlaps) {
        note(p, "slot-taken");
        continue;
      }
      const auto domain = component->domain();
      if (domain->kind() == ir::DomainKind::Region) {
        auto a = domain->points()->Get(0), b = domain->points()->Get(1);
        if (p.pose.x < a->x() || p.pose.x > b->x() || p.pose.y < a->y() || p.pose.y > b->y()) {
          note(p, "outside-domain");
          continue;
        }
      }
      // Cheap pre-check against this cluster's already attached members (the
      // corner case the taken intervals cannot see), then the full legality.
      {
        const auto &shape = variants[m].at(p.pose.angle_udeg);
        bool sibling_hit = false;
        for (const auto &other : cluster.members)
          if (other.attached && other.part != m &&
              shapes_overlap(shape, p.pose, current(other.part), candidate.pose(other.part), pg::Real(0))) {
            sibling_hit = true;
            break;
          }
        if (sibling_hit) {
          note(p, "sibling");
          continue;
        }
      }
      if (!legal(m, p.pose)) {
        ++rejected_geometry;
        if (trace && tested <= 24) {
          const auto &shape = variants[m].at(p.pose.angle_udeg);
          uint32_t blocker = UINT32_MAX;
          for (uint32_t j = 0; j < placed.size() && blocker == UINT32_MAX; ++j)
            if (placed[j] && j != m && candidate.pose(j).bottom == p.pose.bottom &&
                shapes_overlap(shape, p.pose, current(j), candidate.pose(j), pair_margin(m, j)))
              blocker = j;
          note(p, blocker == UINT32_MAX ? "illegal (edge, exclusion, pads or holes)" : "illegal: margin to", blocker);
        }
        continue;
      }
      note(p, "ACCEPTED");
      candidate.set(m, p.pose);
      placed[m] = 1;
      if (sides[size_t(p.side)].row_angle[size_t(p.row)] < 0)
        sides[size_t(p.side)].row_angle[size_t(p.row)] = p.pose.angle_udeg;
      taken.push_back({p.t0, p.t1});
      side_order[size_t(p.side)].push_back({anchor.x * sides[size_t(p.side)].t.x + anchor.y * sides[size_t(p.side)].t.y, (p.t0 + p.t1) / 2});
      if (p.row == 0) {
        const auto &ps = variants[m].at(p.pose.angle_udeg);
        const pg::Real pdepth = std::abs(sides[size_t(p.side)].n.x) * pg::Real(ps.bounds.x2 - ps.bounds.x1) / 2 +
                                std::abs(sides[size_t(p.side)].n.y) * pg::Real(ps.bounds.y2 - ps.bounds.y1) / 2;
        sides[size_t(p.side)].row0_outer = std::max(sides[size_t(p.side)].row0_outer, gap + 2 * pdepth);
      }
      const pg::Point delta{pg::Real(p.pose.x - owner_pose.x), pg::Real(p.pose.y - owner_pose.y)};
      member.offset = pg::rotate(delta, -pg::Real(owner_pose.angle_udeg));
      member.angle_delta = wrap_angle(int64_t(p.pose.angle_udeg) - owner_pose.angle_udeg);
      member.attached = true;
      ++attached;
      ++cluster_members_placed;
      done = true;
      break;
    }
    if (!done) {
      ++cluster_members_fallback;
      if (proposals.empty())
        ++cluster_fallback_no_slot;
      else {
        ++cluster_fallback_illegal;
        // Classify the first blocker of the best-scored slot.
        const auto &p = proposals.front();
        const auto &shape = variants[m].at(p.pose.angle_udeg);
        const char *why = "pads-or-holes";
        uint32_t blocker = UINT32_MAX;
        if (!inside_board(shape, p.pose, component->overhang_nm()))
          why = "board-edge", ++fb_board;
        else {
          bool found = false;
          for (uint32_t j = 0; j < placed.size() && !found; ++j)
            if (placed[j] && j != m && candidate.pose(j).bottom == p.pose.bottom &&
                shapes_overlap(shape, p.pose, current(j), candidate.pose(j), pair_margin(m, j))) {
              found = true;
              blocker = j;
              if (j == cluster.owner)
                why = "owner", ++fb_owner;
              else if (owner_of[j] == cluster.owner)
                why = "sibling", ++fb_sibling;
              else if (owner_of[j] != UINT32_MAX)
                why = "other-member", ++fb_other_member;
              else
                why = "other-part", ++fb_other_part;
            }
          if (!found)
            ++fb_pads;
        }
        if (fallback_examples.size() < 12)
          fallback_examples.push_back(std::string("\"") + d->components()->Get(m)->reference()->str() + " @ " +
                                      d->components()->Get(cluster.owner)->reference()->str() + ": " + why +
                                      (blocker == UINT32_MAX ? "" : " " + d->components()->Get(blocker)->reference()->str()) + "\"");
      }
    }
  }
  }
  return attached;
}
// ---- Part 6: cluster_move ----
// Rigid move of an owner and its attached members for annealing. 0: skipped (domain), 1: accepted, 2: rejected.
int cluster_move(uint32_t owner, const pcbdc_pose &pose, double temperature, JointEvaluator &ev,
                 std::mt19937_64 &random, std::uniform_real_distribution<double> &unit,
                 uint64_t &illegal) {
  auto &cluster = clusters[size_t(cluster_of[owner])];
  std::vector<std::pair<uint32_t, pcbdc_pose>> moves{{owner, pose}};
  for (const auto &m : cluster.members) {
    if (!m.attached)
      continue;
    pcbdc_pose target;
    if (!member_pose(m, pose, target))
      return 0;
    moves.push_back({m.part, target});
  }
  ++cluster_moves;
  std::vector<pcbdc_pose> old;
  double change = 0;
  for (const auto &[p, q] : moves) {
    old.push_back(candidate.pose(p));
    change += ev.delta(p, q);
    ev.commit(p, q);
  }
  auto rollback_evaluator = [&] {
    for (size_t k = moves.size(); k-- > 0;)
      ev.commit(moves[k].first, old[k]);
  };
  if (change > 0 && unit(random) >= std::exp(-change / temperature)) {
    rollback_evaluator();
    return 2;
  }
  for (const auto &[p, q] : moves)
    placed[p] = 0;
  size_t done = 0;
  bool ok = true;
  for (; done < moves.size(); ++done) {
    const auto &[p, q] = moves[done];
    if (!legal(p, q)) {
      ok = false;
      break;
    }
    candidate.set(p, q);
    placed[p] = 1;
  }
  if (!ok) {
    for (size_t k = 0; k < done; ++k)
      candidate.set(moves[k].first, old[k]);
    for (const auto &[p, q] : moves)
      placed[p] = 1;
    rollback_evaluator();
    ++illegal;
    return 2;
  }
  ++cluster_moves_accepted;
  return 1;
}
