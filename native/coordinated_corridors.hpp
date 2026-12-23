// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Three member functions of coordinated::Planner, kept in a file of their own.
//
// Not a standalone header. coordinated.hpp includes it inside the body of struct Planner, so
// these functions use the planner's fields and methods directly and are called from negotiate().
// They only propose alternatives, each tested with the exact geometry rules; nothing is laid.
//
// Parts: corridor_spine (a centreline with several bends through free space for a group of
// tasks); joint_corridors (alternatives for neighbouring tasks that run side by side along one
// spine, each lane with its own escapes and tested copper); conflict_patterns (a new alternative
// for one task, shifted away from the copper it conflicts with).
std::vector<RoutePoint> corridor_spine(const std::vector<uint32_t> &group,
                                       int64_t spacing) {
  geometry->overlay({});
  std::vector<uint32_t> key_terminals;
  for(auto id:group) {
    const auto branch=corridor_branch(id);
    key_terminals.insert(key_terminals.end(),{id,branch.a,branch.b});
  }
  if (auto found = spine_cache.find(key_terminals); found != spine_cache.end()) {
    ++spine_cache_hits;
    return found->second;
  }
  int64_t width = 0, clearance = 0;
  for (auto id : group) {
    auto n = d()->nets()->Get(corridor_branch(id).net);
    width = std::max(width, n->width_nm());
    clearance = std::max(clearance, n->clearance_nm());
  }
  width += int64_t(group.size() - 1) * spacing;
  auto key = std::pair{width, clearance};
  auto &envelope = envelopes[key];
  if (!envelope) {
    ScopedSeconds timer{bundle_resources_s};
    auto value = std::make_unique<Envelope>();
    value->resources = std::make_shared<GlobalResources>(candidate, r().pitch);
    auto &resource = *value->resources;
    resource.classes = {{width, clearance}};
    resource.net_class.assign(d()->nets()->size(), 0);
    resource.slots =
        resource.cells * (2 * uint32_t(resource.layers.size()) + 1);
    Hash identity;
    identity.add(r().key.data(), r().key.size());
    identity.integer(width);
    identity.integer(clearance);
    resource.key = identity.finish();
    auto bytes = uint64_t(resource.slots) * sizeof(uint16_t);
    if (envelope_payload_bytes + bytes > 256 * 1024 * 1024) {
      termination = "channel-envelope-memory-budget";
      throw PlanGeometryStop();
    }
    resource.build(candidate, base.deadline);
    envelope_payload_bytes += bytes;
    value->channels =
        std::make_shared<ChannelResources>(resource, base.deadline);
    value->footprints =
        std::make_unique<channel::Footprints>(resource, *candidate.db);
    value->scene = std::make_unique<channel::Scene>(resource, *candidate.db,
                                                    *value->footprints);
    value->scene->set(UINT32_MAX, seed.copper);
    envelope = std::move(value);
  }
  auto branch = corridor_branch(group.front());
  geometry->overlay({});
  auto sources = tree_ports(branch.a, candidate.pad(branch.b)),
       targets = tree_ports(branch.b, candidate.pad(branch.a));
  ScopedSeconds timer{bundle_search_s};
  channel::Query query(candidate, *envelope->resources, *envelope->channels,
                       *geometry, *envelope->scene, branch.net, base.deadline,
                       base.state->options.connection_expansions);
  auto result = query.route(sources, targets);
  ++channel_queries;
  channel_expansions += result.expansions;
  channel_labels += result.labels;
  channel_work_limits += result.work_limited;
  auto raw = std::move(result.path);
  if (raw.size() < 2)
    return raw;
  const auto &grid = *envelope->resources;
  auto on_grid = [&](RoutePoint p) {
    if ((p.point.x - grid.x0) % grid.pitch ||
        (p.point.y - grid.y0) % grid.pitch)
      return false;
    auto x = (p.point.x - grid.x0) / grid.pitch,
         y = (p.point.y - grid.y0) / grid.pitch;
    auto l =
        uint32_t(std::find(grid.layers.begin(), grid.layers.end(), p.layer) -
                 grid.layers.begin());
    if (l >= grid.layers.size() || x <= 0 || y <= 0 || x + 1 >= grid.nx ||
        y + 1 >= grid.ny)
      return false;
    for (auto [xx, yy, axis] :
         std::array<std::tuple<int64_t, int64_t, uint32_t>, 4>{
             {{x, y, 0}, {x - 1, y, 0}, {x, y, 1}, {x, y - 1, 1}}})
      if (grid.owners[grid.edge(
              0, l, axis, uint32_t(yy) * grid.nx + uint32_t(xx))] != free_owner)
        return false;
    return true;
  };
  size_t first = 0, last = raw.size() - 1;
  while (first < last && !on_grid(raw[first]))
    ++first;
  while (last > first && !on_grid(raw[last]))
    --last;
  auto legal = [&](RoutePoint a, RoutePoint b) {
    if (a.layer != b.layer ||
        (a.point.x != b.point.x && a.point.y != b.point.y))
      return false;
    auto layer =
        uint32_t(std::find(grid.layers.begin(), grid.layers.end(), a.layer) -
                 grid.layers.begin());
    if (layer >= grid.layers.size())
      return false;
    auto x1 = (a.point.x - grid.x0) / grid.pitch,
         y1 = (a.point.y - grid.y0) / grid.pitch,
         x2 = (b.point.x - grid.x0) / grid.pitch,
         y2 = (b.point.y - grid.y0) / grid.pitch;
    if (std::min(x1, x2) < 0 || std::min(y1, y2) < 0 ||
        std::max(x1, x2) >= grid.nx || std::max(y1, y2) >= grid.ny)
      return false;
    auto dx = x2 == x1 ? 0 : (x2 > x1 ? 1 : -1),
         dy = y2 == y1 ? 0 : (y2 > y1 ? 1 : -1);
    while (x1 != x2 || y1 != y2) {
      auto x = std::min(x1, x1 + dx), y = std::min(y1, y1 + dy);
      if (grid.owners[grid.edge(0, layer, dy != 0,
                                uint32_t(y) * grid.nx + uint32_t(x))] !=
          free_owner)
        return false;
      x1 += dx;
      y1 += dy;
    }
    return true;
  };
  std::vector<RoutePoint> smooth{raw[first]};
  while (first < last) {
    bool shortcut = false;
    for (size_t j = last; j > first; --j) {
      if (!on_grid(raw[j]))
        continue;
      for (auto bend : {pcbdc_point{raw[first].point.x, raw[j].point.y},
                        pcbdc_point{raw[j].point.x, raw[first].point.y}}) {
        RoutePoint corner{bend, raw[first].layer};
        if (!legal(raw[first], corner) || !legal(corner, raw[j]))
          continue;
        smooth.push_back(corner);
        smooth.push_back(raw[j]);
        first = j;
        shortcut = true;
        break;
      }
      if (shortcut)
        break;
    }
    if (!shortcut) {
      ++first;
      smooth.push_back(raw[first]);
    }
  }
  auto path = compact_path(smooth);
  spine_cache.emplace(key_terminals, path);
  return path;
}
// Alternatives for neighbouring tasks whose order allows them to run side by side through one
// corridor with several bends. Every lane has its own net, its own escapes and its own tested
// copper; a shifted copy of the centreline is never assumed to fit without those tests.
void joint_corridors() {
  ScopedSeconds timer{joint_corridors_s};
  auto pairs = conflicts(selected);
  std::vector<uint8_t> used(tasks.size());
  for (auto [first, second] : pairs) {
    if (used[first] || used[second])
      continue;
    corridor_branches.clear();
    auto eligible = [&](uint32_t id) {
      return selected[id] >= 0 && !tasks[id].bundle &&
             !tasks[id].fill_dependent &&
             (tasks[id].branches.size() == 1 || tasks[id].net_tree) &&
             corridor_branch(id).tap == absent;
    };
    if (!eligible(first) || !eligible(second))
      continue;
    // Match a tree's trunk to the actual neighboring traffic, rather than
    // mistaking its first short MST obligation for the whole net's direction.
    if(tasks[first].net_tree && !tasks[second].net_tree)std::swap(first,second);
    if(tasks[first].net_tree) {
      auto longest=std::tuple{int64_t(-1),0u,0u};
      for(size_t g=0;g<tasks[first].tree_nodes.size();++g)
        for(size_t h=0;h<g;++h)
          for(auto a:tasks[first].tree_nodes[g])for(auto b:tasks[first].tree_nodes[h]) {
            auto p=candidate.pad(a),q=candidate.pad(b);
            longest=std::max(longest,std::tuple{std::abs(p.x-q.x)+std::abs(p.y-q.y),a,b});
          }
      auto [length,a,b]=longest;(void)length;
      corridor_branches[first]={tasks[first].branches[0].net,a,b};
    }
    auto reference = corridor_branch(first);
    auto source = candidate.pad(reference.a),
         target = candidate.pad(reference.b);
    auto near = [&](uint32_t id) {
      auto distance = [](pcbdc_point p, pcbdc_point q) {
        return std::abs(p.x - q.x) + std::abs(p.y - q.y);
      };
      if(tasks[id].net_tree) {
        auto best=std::tuple{INT64_MAX,0u,0u};
        for(size_t g=0;g<tasks[id].tree_nodes.size();++g)
          for(size_t h=0;h<g;++h)
            for(auto a:tasks[id].tree_nodes[g])for(auto b:tasks[id].tree_nodes[h]) {
              auto p=candidate.pad(a),q=candidate.pad(b);
              auto score=std::min(std::max(distance(p,source),distance(q,target)),
                                  std::max(distance(q,source),distance(p,target)));
              best=std::min(best,std::tuple{score,a,b});
            }
        auto [score,a,b]=best;(void)score;
        corridor_branches[id]={tasks[id].branches[0].net,a,b};
      }
      auto b = corridor_branch(id);
      if (b.net == reference.net)
        return false;
      auto a = candidate.pad(b.a), c = candidate.pad(b.b);
      return std::min(std::max(distance(a, source), distance(c, target)),
                      std::max(distance(c, source), distance(a, target))) <=
             8'000'000;
    };
    if (!near(second))
      continue;
    std::vector<uint32_t> group{first, second};
    for (uint32_t id = 0; id < tasks.size() && group.size() < 8; ++id)
      if (id != first && id != second && !used[id] && eligible(id) && near(id))
        group.push_back(id);
    for (auto id : group)
      used[id] = 1;
    bool horizontal =
        std::abs(target.x - source.x) >= std::abs(target.y - source.y);
    auto aligned_source = [&](uint32_t id) {
      auto b = corridor_branch(id);
      auto a = candidate.pad(b.a), c = candidate.pad(b.b);
      return std::abs(a.x - source.x) + std::abs(a.y - source.y) <=
                     std::abs(c.x - source.x) + std::abs(c.y - source.y)
                 ? a
                 : c;
    };
    std::sort(group.begin(), group.end(), [&](auto a, auto b) {
      auto p = aligned_source(a), q = aligned_source(b);
      return horizontal ? std::tie(p.y, p.x, a) < std::tie(q.y, q.x, b)
                        : std::tie(p.x, p.y, a) < std::tie(q.x, q.y, b);
    });
    int64_t spacing = 0;
    for (auto id : group) {
      auto n = d()->nets()->Get(corridor_branch(id).net);
      spacing = std::max(spacing, n->width_nm() + n->clearance_nm() + 2);
    }
    spacing = ((spacing + r().pitch - 1) / r().pitch) * r().pitch;
    auto local_conflicts = [&](const std::vector<int32_t> &choice) {
      uint32_t count = 0;
      for (auto [a, b] : conflicts(choice))
        if (std::find(group.begin(), group.end(), a) != group.end() ||
            std::find(group.begin(), group.end(), b) != group.end())
          ++count;
      return count;
    };
    auto current = local_conflicts(selected);
    std::vector<int32_t> best_choice = selected;
    auto raw = corridor_spine(group, spacing);
    {
      std::ostringstream record;
      record << "{\"group\":[";
      for (size_t i = 0; i < group.size(); ++i) {
        if (i)
          record << ',';
        record << group[i];
      }
      record << "],\"spacing_nm\":" << spacing << ",\"spine\":[";
      for (size_t i = 0; i < raw.size(); ++i) {
        if (i)
          record << ',';
        record << '[' << raw[i].point.x << ',' << raw[i].point.y << ','
               << raw[i].layer << ']';
      }
      record << "]}";
      corridor_diagnostics.push_back(record.str());
    }
    if (raw.size() < 2)
      continue;
    {
      size_t begin = 0, end = raw.size() - 1;
      auto orthogonal = [](RoutePoint a, RoutePoint b) {
        return a.layer == b.layer &&
               ((a.point.x == b.point.x) != (a.point.y == b.point.y));
      };
      while (begin < end && !orthogonal(raw[begin], raw[begin + 1]))
        ++begin;
      while (end > begin && !orthogonal(raw[end - 1], raw[end]))
        --end;
      if (end <= begin + 1)
        continue;
      std::vector<RoutePoint> spine(raw.begin() + begin, raw.begin() + end + 1);
      bool valid = true;
      for (size_t i = 1; i < spine.size(); ++i)
        valid &= orthogonal(spine[i - 1], spine[i]) &&
                 spine[i].layer == spine[0].layer;
      if (!valid)
        continue;
      auto distance = [](pcbdc_point p, pcbdc_point q) {
        return std::abs(p.x - q.x) + std::abs(p.y - q.y);
      };
      if (distance(spine.back().point, source) <
          distance(spine.front().point, source))
        std::reverse(spine.begin(), spine.end());
      // Put bundle boundary ports beyond the whole terminal bank. A spine
      // starting beside just one terminal forces the other lanes to double
      // back through the fanout, even when the corridor itself is wide
      // enough.
      auto long_segment =
          std::max<int64_t>(2'000'000, int64_t(group.size() - 1) * spacing);
      while (spine.size() > 2 &&
             distance(spine[0].point, spine[1].point) < long_segment)
        spine.erase(spine.begin());
      while (spine.size() > 2 && distance(spine[spine.size() - 2].point,
                                          spine.back().point) < long_segment)
        spine.pop_back();
      auto bank_boundary = [&](bool at_source) {
        auto index = at_source ? size_t(0) : spine.size() - 1,
             neighbor = at_source ? size_t(1) : spine.size() - 2;
        auto p = spine[index].point, q = spine[neighbor].point;
        int64_t dx = q.x == p.x ? 0 : (q.x > p.x ? 1 : -1),
                dy = q.y == p.y ? 0 : (q.y > p.y ? 1 : -1);
        auto extent = dx * p.x + dy * p.y;
        for (auto id : group) {
          auto b = corridor_branch(id);
          auto a = candidate.pad(b.a), c = candidate.pad(b.b);
          if (distance(c, source) < distance(a, source))
            std::swap(a, c);
          auto terminal = at_source ? a : c;
          extent =
              std::max(extent, dx * terminal.x + dy * terminal.y + 2 * spacing);
        }
        extent = std::min(extent, dx * q.x + dy * q.y);
        spine[index].point = {p.x + dx * (extent - dx * p.x - dy * p.y),
                              p.y + dy * (extent - dx * p.x - dy * p.y)};
      };
      bank_boundary(true);
      bank_boundary(false);
      spine = compact_path(spine);
      if (spine.size() < 2)
        continue;
      for (int direction : {-1, 1})
        for (int base_offset :
             {-int(group.size() - 1) / 2, -int(group.size()) / 2}) {
          check();
          ++joint_corridor_trials;
          std::vector<Alternative> proposed(group.size());
          std::vector<std::vector<Alternative>> choices(group.size());
          bool possible = true;
          for (size_t lane = 0; lane < group.size() && possible; ++lane) {
            auto id = group[lane];
            auto branch = corridor_branch(id);
            auto layer = spine[0].layer;
            if (!(d()->nets()->Get(branch.net)->allowed_layers() &
                  (uint32_t(1) << layer))) {
              possible = false;
              break;
            }
            auto offset =
                int64_t(direction * (base_offset + int(lane))) * spacing;
            auto normal = [](RoutePoint a, RoutePoint b) {
              return pcbdc_point{
                  a.point.y == b.point.y ? 0 : (a.point.y > b.point.y ? 1 : -1),
                  a.point.x == b.point.x ? 0
                                         : (a.point.x < b.point.x ? 1 : -1)};
            };
            std::vector<RoutePoint> path;
            for (size_t j = 0; j < spine.size(); ++j) {
              auto previous = normal(spine[j ? j - 1 : 0], spine[j ? j : 1]);
              auto next = normal(spine[j + 1 < spine.size() ? j : j - 1],
                                 spine[j + 1 < spine.size() ? j + 1 : j]);
              auto dot = previous.x * next.x + previous.y * next.y;
              if (dot < 0) {
                possible = false;
                break;
              }
              path.push_back({{spine[j].point.x +
                                   offset * (previous.x + next.x) / (1 + dot),
                               spine[j].point.y +
                                   offset * (previous.y + next.y) / (1 + dot)},
                              layer});
            }
            if (!possible || !geometry->legal(copper(path, branch.net))) {
              possible = false;
              break;
            }
            auto a = candidate.pad(branch.a);
            if (distance(path.back().point, a) <
                distance(path.front().point, a))
              std::reverse(path.begin(), path.end());
            auto ap = ports(branch.a, layer, path.front().point, 4),
                 bp = ports(branch.b, layer, path.back().point, 4);
            for (auto &a : ap)
              for (auto &b : bp)
                for (int bends = 0; bends < 4; ++bends) {
                  auto p = a;
                  auto u = a.back().point, v = path.front().point;
                  p.push_back(
                      {bends & 1 ? pcbdc_point{u.x, v.y} : pcbdc_point{v.x, u.y},
                       layer});
                  p.insert(p.end(), path.begin(), path.end());
                  u = path.back().point;
                  v = b.back().point;
                  p.push_back(
                      {bends & 2 ? pcbdc_point{u.x, v.y} : pcbdc_point{v.x, u.y},
                       layer});
                  for (auto it = b.rbegin(); it != b.rend(); ++it)
                    p.push_back(*it);
                  Alternative alternative;
                  alternative.pattern = "joint-channel-offset";
                  alternative.layer = layer;
                  alternative.spacing = spacing;
                  alternative.corridor = offset;
                  if (add_path(tasks[id], alternative, branch, std::move(p),
                               id)) {
                    finish(alternative);
                    choices[lane].push_back(std::move(alternative));
                  }
                }
            possible = !choices[lane].empty();
          }
          {
            std::ostringstream record;
            record << "{\"direction\":" << direction
                   << ",\"base_offset\":" << base_offset << ",\"choices\":[";
            for (size_t i = 0; i < choices.size(); ++i) {
              if (i)
                record << ',';
              record << choices[i].size();
            }
            record << "]}";
            corridor_diagnostics.push_back(record.str());
          }
          if (!possible)
            continue;
          uint32_t nodes = 0;
          std::vector<pcbdc_copper> occupied;
          std::function<bool(size_t)> choose = [&](size_t lane) {
            check();
            if (++nodes > 4096)
              return false;
            if (lane == group.size())
              return true;
            for (const auto &a : choices[lane]) {
              if (conflicts(a.copper, occupied))
                continue;
              auto size = occupied.size();
              occupied.insert(occupied.end(), a.copper.begin(), a.copper.end());
              proposed[lane] = a;
              if (choose(lane + 1))
                return true;
              occupied.resize(size);
            }
            return false;
          };
          if (!choose(0))
            continue;
          // Trunks are a joint reservation, not a substitute for the remaining
          // tree terminals. Grow every tree around all other reserved lanes,
          // preserving explicit parent dependencies and exact via exclusions.
          for(size_t lane=0;lane<group.size() && possible;++lane) {
            auto id=group[lane];
            if(!tasks[id].net_tree)continue;
            std::vector<pcbdc_copper> neighbors;
            for(size_t other=0;other<group.size();++other)if(other!=lane)
              neighbors.insert(neighbors.end(),proposed[other].copper.begin(),proposed[other].copper.end());
            auto completed=make_tree_pattern(id,0,&proposed[lane],&neighbors);
            possible=completed.paths.size()==tasks[id].branches.size() &&
                     !conflicts(completed.copper,neighbors);
            // Keep failed/partial tree alternatives inspectable and eligible
            // for later negotiation; only complete groups can commit here.
            tasks[id].alternatives.push_back(completed);
            if(possible)proposed[lane]=std::move(completed);
          }
          if(!possible)continue;
          auto trial = selected;
          for (size_t lane = 0; lane < group.size(); ++lane) {
            auto id = group[lane];
            trial[id] = int32_t(tasks[id].alternatives.size());
            tasks[id].alternatives.push_back(std::move(proposed[lane]));
          }
          auto count = local_conflicts(trial);
          if (count < current) {
            current = count;
            best_choice = trial;
          }
          if (!current)
            break;
        }
    }
    if (best_choice != selected) {
      selected = std::move(best_choice);
      ++joint_corridor_commits;
      for (auto id : group)
        channel_scene->set(id,
                           tasks[id].alternatives[size_t(selected[id])].copper);
    }
  }
}
int32_t conflict_patterns(uint32_t id, int32_t choice, uint32_t iteration) {
  ScopedSeconds timer{adaptive_patterns_s};
  if (choice < 0 || tasks[id].bundle || tasks[id].branches.size() != 1 ||
      tasks[id].branches[0].tap != absent)
    return choice;
  const auto original = tasks[id].alternatives[size_t(choice)];
  if (original.paths.size() != 1)
    return choice;
  auto branch = tasks[id].branches[0];
  branch.a = original.paths.front().a;
  branch.b = original.paths.front().b;
  auto n = d()->nets()->Get(branch.net);
  auto score = [&](const Alternative &a) {
    uint32_t collisions = 0;
    for (uint32_t j = 0; j < tasks.size(); ++j)
      if (j != id && selected[j] >= 0) {
        const auto &b = tasks[j].alternatives[size_t(selected[j])];
        if (a.bounds.meets(b.bounds) && conflicts(a.copper, b.copper))
          ++collisions;
      }
    double cost = a.length + double(a.vias) * 2'000'000 +
                  double(collisions) * (iteration + 1) * 100'000'000;
    for (auto i : a.bins)
      cost += double(history[i]) * 1'000'000;
    return std::pair{cost, collisions};
  };
  auto [best_cost, best_collisions] = score(original);
  if (!best_collisions)
    return choice;
  auto best_choice = choice;
  const auto &path = original.paths.front().path;
  for (size_t k = 1; k < path.size(); ++k) {
    const auto a = path[k - 1], b = path[k];
    if (a.layer != b.layer ||
        (a.point.x != b.point.x && a.point.y != b.point.y))
      continue;
    bool horizontal = a.point.y == b.point.y;
    pcbdc_copper segment{
        a.point.x,     a.point.y, b.point.x,           b.point.y,
        n->width_nm(), 0,         int32_t(branch.net), uint32_t(1) << a.layer};
    std::vector<int64_t> coordinates;
    for (uint32_t j = 0; j < tasks.size(); ++j)
      if (j != id && selected[j] >= 0)
        for (const auto &obstacle :
             tasks[j].alternatives[size_t(selected[j])].copper)
          if (copper_conflict(*candidate.db, segment, obstacle)) {
            auto gap = std::max(
                n->clearance_nm(),
                d()->nets()->Get(uint32_t(obstacle.net))->clearance_nm());
            auto radius = (n->width_nm() + obstacle.width_nm + 1) / 2 + gap + 2;
            auto lo = horizontal ? std::min(obstacle.y1, obstacle.y2)
                                 : std::min(obstacle.x1, obstacle.x2);
            auto hi = horizontal ? std::max(obstacle.y1, obstacle.y2)
                                 : std::max(obstacle.x1, obstacle.x2);
            coordinates.push_back(
                int64_t(std::floor(double(lo - radius) / r().pitch)) *
                r().pitch);
            coordinates.push_back(
                int64_t(std::ceil(double(hi + radius) / r().pitch)) *
                r().pitch);
          }
    std::sort(coordinates.begin(), coordinates.end());
    coordinates.erase(std::unique(coordinates.begin(), coordinates.end()),
                      coordinates.end());
    for (auto coordinate : coordinates) {
      check();
      ++adaptive_pattern_trials;
      std::vector<RoutePoint> proposal(path.begin(), path.begin() + k);
      proposal.push_back({horizontal ? pcbdc_point{a.point.x, coordinate}
                                     : pcbdc_point{coordinate, a.point.y},
                          a.layer});
      proposal.push_back({horizontal ? pcbdc_point{b.point.x, coordinate}
                                     : pcbdc_point{coordinate, b.point.y},
                          a.layer});
      proposal.insert(proposal.end(), path.begin() + k, path.end());
      Alternative alternative;
      alternative.pattern = "conflict-boundary-zigzag";
      alternative.layer = a.layer;
      alternative.corridor = coordinate;
      if (!add_path(tasks[id], alternative, branch, std::move(proposal), id))
        continue;
      finish(alternative);
      auto [cost, collisions] = score(alternative);
      if (cost >= best_cost)
        continue;
      best_cost = cost;
      best_collisions = collisions;
      best_choice = int32_t(tasks[id].alternatives.size());
      tasks[id].alternatives.push_back(std::move(alternative));
      ++adaptive_pattern_paths;
      if (!best_collisions)
        return best_choice;
    }
  }
  return best_choice;
}
