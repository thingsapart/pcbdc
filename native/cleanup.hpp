// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// Cleanup: removing generated copper that connects nothing.
//
// Not a standalone header. router.cpp includes it after package_access.hpp, inside namespace
// pcbdc::native; it uses audit_connectivity, RouteState, namespace package and the access hooks.
//
// The work is done on the exact contact graph of copper objects, not on a spanning tree of the
// net: a via touched by one track only may go, but a via that joins two tracks must stay, even
// when both tracks are on the same layer. Everything happens on a copy of the candidate, which
// replaces the original only after the new copper has been audited and every pad group,
// plane anchor and owned escape is shown to survive.
//
// Parts: CleanupCounts; cleanup_copper_pass (one pass: build the graph, replace escapes that a
// completed net no longer needs, remove dead ends and contained duplicates, break small
// redundant loops, trim track ends back to their last contact, verify and store);
// cleanup_copper (repeats passes until nothing changes, at most 32, and writes the report).
struct CleanupCounts {
  std::vector<uint32_t> removed, trimmed;
  uint32_t vias=0, orphan=0, released=0;
  double length_mm=0;
};
std::string cleanup_copper_pass(Candidate &candidate, double seconds, bool final_cleanup,
                               CleanupCounts &counts) {
  using Clock = std::chrono::steady_clock;
  const auto start = Clock::now();
  package::Deadline deadline(seconds);
  require(candidate.routing &&
              candidate.routing->pose_digest == candidate.pose_digest() &&
              candidate.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT,
          "Cleanup requires current exact copper; revalidate checked seeds first");
  access_validate(candidate);
  const auto &old = *candidate.routing;
  const auto d = candidate.db->design;
  const auto np = d->pads()->size(), nc = uint32_t(old.copper.size());
  std::vector<std::pair<uint32_t, uint32_t>> contacts;
  auto before = audit_connectivity(candidate, old, false, nullptr, &contacts, true);
  require(before->verified, "Cleanup contact graph incomplete; no changes made");
  deadline.check();
  const auto graph_end = Clock::now();
  std::vector<std::vector<uint32_t>> edges(size_t(np) + nc);
  for (auto [a, b] : contacts) {
    edges[a].push_back(b);
    edges[b].push_back(a);
  }
  for (auto &neighbors : edges)
    std::sort(neighbors.begin(), neighbors.end());
  auto planes = declared_plane_nets(*candidate.db);
  // A net that is now completely connected no longer needs a short reserved escape as proof
  // of access: its access record is replaced by the real path from pad to pad, in this same
  // transaction. Nets that are still incomplete keep every reserved escape.
  std::vector<uint8_t> releasable(planes.size(), final_cleanup), changed_net(planes.size());
  for (const auto &[net, pads] : before->groups) {
    const auto count = candidate.db->net_offsets[net + 1] -
                       candidate.db->net_offsets[net];
    if (!planes[net] && pads.size() == count && count > 1)
      for (auto p : pads)
        if (d->pads()->Get(p)->component() !=
            d->pads()->Get(pads.front())->component())
          releasable[net] = 1;
  }
  std::set<CopperKey> protected_keys;
  if (candidate.packages)
    for (const auto &plan : candidate.packages->plans)
      if (plan.active) {
        for (auto m : plan.owned) protected_keys.insert(copper_key(m));
        for (const auto &contact : plan.contacts)
          if (contact.copper) protected_keys.insert(copper_key(*contact.copper));
      }
  if (candidate.access)
    for (auto [pad, m] : candidate.access->owned) {
      (void)pad;
      if (!releasable[uint32_t(m.net)]) protected_keys.insert(copper_key(m));
    }
  std::vector<uint8_t> protected_node(edges.size()), anchored(edges.size()),
      removed(edges.size()), queued(edges.size());
  for (uint32_t p = 0; p < np; ++p) protected_node[p] = 1;
  uint32_t protected_count = 0;
  std::vector<uint32_t> plane_layers(planes.size());
  for (auto plane : *d->planes()) plane_layers[plane->net()] |= uint32_t(1)<<plane->layer();
  for (uint32_t i = 0; i < nc; ++i) {
    auto m = old.copper[i];
    // In final mode only real plane anchors are protected, not every loose end of a
    // plane net. Further down, every old group of anchors and pads is shown to survive
    // before the repair contract is attached to the new copper.
    const bool plane_anchor = planes[uint32_t(m.net)] &&
        (!final_cleanup || m.drill_nm || (m.layers & plane_layers[uint32_t(m.net)]));
    protected_node[np + i] = plane_anchor ||
                             protected_keys.contains(copper_key(m));
    protected_count += protected_node[np + i];
  }
  for (uint32_t i = 0; i < edges.size(); ++i)
    if (protected_node[i]) anchored[before->components[i]] = 1;
  uint32_t orphan_count = 0;
  std::vector<uint32_t> queue;
  for (uint32_t i = np; i < edges.size(); ++i) {
    if (!anchored[before->components[i]]) {
      removed[i] = 1;
      ++orphan_count;
    } else if (!protected_node[i]) {
      queue.push_back(i);
      queued[i] = 1;
    }
  }
  uint64_t neighbor_tests = 0;
  std::vector<uint32_t> neighbors;
  for (size_t at = 0; at < queue.size(); ++at) {
    if ((at & 255) == 0) deadline.check();
    const auto id = queue[at];
    queued[id] = 0;
    if (removed[id]) continue;
    neighbors.clear();
    for (auto n : edges[id]) if (!removed[n]) neighbors.push_back(n);
    // The router lays every via at the board's signal size; a larger via was authored (cell copper) or
    // enlarged on purpose for a power net. Such a via may still be waiting for the track on its other
    // layer, or hang on one track only: neither rule below removes it.
    const bool kept_via = old.copper[id-np].drill_nm > d->rules()->via_drill_nm();
    bool prune = neighbors.size() <= 1 && !kept_via;
    if (!prune && !old.copper[id-np].drill_nm) {
      const auto m=old.copper[id-np];
      // KiCad can report a track that lies wholly inside a longer track as dangling.
      // Removing it changes no copper area, and the longer track touches everything
      // the removed one touched.
      for (auto n : neighbors) {
        if (n<np) continue;
        const auto other=old.copper[n-np];
        if (other.drill_nm || other.width_nm<m.width_nm) continue;
        const auto radius=geo::Real(other.width_nm-m.width_nm)/2;
        bool contained=true;
        for (auto p : {geo::point({m.x1,m.y1}),geo::point({m.x2,m.y2})})
          contained &= geo::segment_distance(p,p,geo::point({other.x1,other.y1}),geo::point({other.x2,other.y2})) <= radius*radius;
        for (auto contact : neighbors)
          if (contact!=n) contained &= std::binary_search(edges[n].begin(),edges[n].end(),contact);
        if (contained) {prune=true;break;}
      }
    }
    if (!prune && neighbors.size() <= 16) {
      // Only stubs at an end point are removed, never a second path in parallel: that
      // two points stay connected does not show that resistance stays within its limit.
      // After a stub is removed, all its contacts must still be connected to each other
      // within their immediate neighbourhood.
      const auto m = old.copper[id - np];
      bool dangling=false;
      if (m.drill_nm) {
        uint32_t layers=0;
        for (uint32_t layer=0;layer<d->layers()->size();++layer) {
          auto point=m;point.layers=uint32_t(1)<<layer;
          for (auto n:neighbors)
            if (n<np ? copper_pad_contact(candidate,n,point) : copper_contact(point,old.copper[n-np]))
              layers|=point.layers;
        }
        dangling=std::popcount(layers)<=1 && !kept_via;
      } else {
        bool attached[2] = {false, false};
        for (unsigned end = 0; end < 2; ++end) {
          auto point = m;
          point.width_nm = 0; // centerline endpoint, not its overlapping end cap
          point.x1 = point.x2 = end ? m.x2 : m.x1;
          point.y1 = point.y2 = end ? m.y2 : m.y1;
          for (auto n : neighbors)
            attached[end] |= n < np ? copper_pad_contact(candidate, n, point)
                                    : copper_contact(point, old.copper[n - np]);
        }
        dangling=!attached[0] || !attached[1];
        if (final_cleanup) {
          unsigned support=0;
          for (auto n:neighbors) {
            bool hit[2]{};
            for (unsigned end=0;end<2;++end) {
              auto point=m;
              point.x1=point.x2=end?m.x2:m.x1;
              point.y1=point.y2=end?m.y2:m.y1;
              hit[end]=n<np ? copper_pad_contact(candidate,n,point)
                            : copper_contact(point,old.copper[n-np]);
            }
            if (hit[0] && hit[1] && n>=np && !old.copper[n-np].drill_nm) {
              const auto other=old.copper[n-np];
              auto distance=[&](int64_t x,int64_t y) {
                return std::min(geo::square(geo::Real(x-other.x1))+geo::square(geo::Real(y-other.y1)),
                                geo::square(geo::Real(x-other.x2))+geo::square(geo::Real(y-other.y2)));
              };
              support |= distance(m.x1,m.y1)<distance(m.x2,m.y2)?1:2;
            } else support |= unsigned(hit[0]) | (unsigned(hit[1])<<1);
          }
          dangling=support!=3;
        }
      }
      if (dangling) {
        bool clique=true;
        for (size_t a=0;clique && a<neighbors.size();++a)
          for (size_t b=a+1;clique && b<neighbors.size();++b) {
            ++neighbor_tests;
            const auto &adj=edges[neighbors[a]];
            clique=std::binary_search(adj.begin(),adj.end(),neighbors[b]);
          }
        if (final_cleanup && !clique) {
          // A small loop of touching pieces can have more than three members. The
          // redundant track is removed only when all of its remaining contacts stay
          // connected to each other, without it, within its immediate neighbourhood.
          uint32_t reached=1;
          for (size_t round=0;round<neighbors.size();++round) {
            const auto previous=reached;
            for (size_t a=0;a<neighbors.size();++a)
              if (reached&(uint32_t(1)<<a))
                for (size_t b=0;b<neighbors.size();++b)
                  if (!(reached&(uint32_t(1)<<b))) {
                    ++neighbor_tests;
                    const auto &adj=edges[neighbors[a]];
                    if (std::binary_search(adj.begin(),adj.end(),neighbors[b])) reached|=uint32_t(1)<<b;
                  }
            if (reached==previous) break;
          }
          prune=reached==(uint32_t(1)<<neighbors.size())-1;
        } else prune=clique;
      }
    }
    if (!prune) continue;
    removed[id] = 1;
    for (auto n : neighbors)
      if (!protected_node[n] && !queued[n]) {
        queue.push_back(n);
        queued[n] = 1;
      }
  }
  std::vector<uint32_t> removed_ids;
  std::vector<uint32_t> trimmed_ids;
  auto copper = old.copper;
  uint32_t vias = 0;
  long double length = 0;
  for (uint32_t i = 0; i < nc; ++i)
    if (removed[np + i]) {
      removed_ids.push_back(i);
      const auto m = old.copper[i];
      changed_net[uint32_t(m.net)] = 1;
      vias += m.drill_nm != 0;
      if (!m.drill_nm) length += std::hypot(double(m.x2-m.x1), double(m.y2-m.y1));
    }
  // A dead end can be part of a track: another track may join it in the middle. The track
  // is shortened to the stretch between its outermost contacts, and every contact it had
  // is verified afterwards.
  for (uint32_t i = 0; i < nc; ++i) {
    if ((i & 255) == 0) deadline.check();
    const auto m = old.copper[i];
    if (removed[np+i] || protected_node[np+i] || m.drill_nm) continue;
    const geo::Point a{geo::Real(m.x1),geo::Real(m.y1)},
        delta{geo::Real(m.x2-m.x1),geo::Real(m.y2-m.y1)};
    const auto norm = delta.x*delta.x+delta.y*delta.y;
    if (norm == 0) continue;
    auto project = [&](geo::Point p) {
      return std::clamp(((p.x-a.x)*delta.x+(p.y-a.y)*delta.y)/norm,geo::Real(0),geo::Real(1));
    };
    auto at = [&](geo::Real t) { return geo::Point{a.x+t*delta.x,a.y+t*delta.y}; };
    geo::Real low = 1, high = 0;
    bool valid = true;
    for (auto n : edges[np+i]) {
      if (removed[n]) continue;
      geo::Real t;
      if (n < np) {
        const auto p = candidate.pad(n);
        t = project({geo::Real(p.x),geo::Real(p.y)});
        auto point = m;
        point.x1=point.x2=std::llround(at(t).x);
        point.y1=point.y2=std::llround(at(t).y);
        if (!copper_pad_contact(candidate,n,point)) { valid=false; break; }
      } else {
        const auto other = copper[n-np];
        const geo::Point b{geo::Real(other.x1),geo::Real(other.y1)},
            z{geo::Real(other.x2),geo::Real(other.y2)};
        std::array<geo::Real,5> choices{0,1,project(b),project(z),0};
        const geo::Point v{z.x-b.x,z.y-b.y};
        const auto cross = delta.x*v.y-delta.y*v.x;
        if (cross != 0) {
          const auto along = ((b.x-a.x)*v.y-(b.y-a.y)*v.x)/cross;
          const auto across = ((b.x-a.x)*delta.y-(b.y-a.y)*delta.x)/cross;
          if (along>=0 && along<=1 && across>=0 && across<=1) choices[4]=along;
        }
        t=0;
        auto best=std::numeric_limits<geo::Real>::infinity();
        for (auto choice : choices) {
          const auto p=at(choice);
          const auto distance=geo::segment_distance(p,p,b,z);
          if (distance<best) {best=distance;t=choice;}
        }
      }
      low=std::min(low,t);high=std::max(high,t);
    }
    if (!valid || high<=low) continue;
    auto clipped=m;
    clipped.x1=std::llround(at(low).x);clipped.y1=std::llround(at(low).y);
    clipped.x2=std::llround(at(high).x);clipped.y2=std::llround(at(high).y);
    const auto saved=std::sqrt(norm)-std::hypot(geo::Real(clipped.x2-clipped.x1),geo::Real(clipped.y2-clipped.y1));
    if (saved<1'000) continue;
    for (auto n : edges[np+i])
      if (!removed[n]) valid &= n<np ? copper_pad_contact(candidate,n,clipped)
                                    : copper_contact(clipped,copper[n-np]);
    if (!valid) continue;
    copper[i]=clipped;
    trimmed_ids.push_back(i);
    changed_net[uint32_t(m.net)]=1;
    length+=saved;
  }
  const auto prune_end = Clock::now();
  uint32_t released_terminals = 0;
  if (!removed_ids.empty() || !trimmed_ids.empty()) {
    Candidate staged = candidate;
    auto state = std::make_shared<RouteState>(old);
    state->copper.clear();
    state->index = CopperGrid(*candidate.db);
    for (uint32_t i = 0; i < nc; ++i)
      if (!removed[np + i]) {
        state->index.insert(copper[i], uint32_t(state->copper.size()));
        state->copper.push_back(copper[i]);
      }
    auto after = audit_connectivity(staged, *state, false);
    require(after->verified, "Cleanup final contact audit incomplete");
    for (const auto &[net, pads] : before->groups) {
      (void)net;
      for (auto p : pads)
        require(after->components[p] == after->components[pads.front()],
                "Cleanup split a native terminal group; rolled back");
    }
    // Protected copper was not changed. Each protected object must still be in a group
    // with the same pads as before; that covers all vias of plane nets and all tracks on a
    // plane's layer. It shows that removing dead ends on other layers cannot separate a pad
    // from any plane anchor it had.
    std::map<uint32_t,uint32_t> anchor_groups;
    uint32_t kept=0;
    for (uint32_t id=0;id<edges.size();++id) {
      const auto next=id<np ? id : np+kept;
      if (id>=np && !removed[id]) ++kept;
      if (!protected_node[id]) continue;
      auto [it,inserted]=anchor_groups.emplace(before->components[id],after->components[next]);
      require(inserted || it->second==after->components[next],
              "Cleanup split a protected anchor component; rolled back");
    }
    if (candidate.repair_contract) {
      if (final_cleanup) {
        auto contract=std::make_shared<RepairContract>(*candidate.repair_contract);
        contract->plane_copper.clear();
        for (auto m : state->copper)
          if (planes[uint32_t(m.net)]) contract->plane_copper.push_back(m);
        contract->digest=repair_contract_digest(*contract);
        staged.repair_contract=contract;
      }
      require(repair_contract_preserved(staged, *staged.repair_contract, *state, *after),
              "Cleanup broke checked connectivity; rolled back");
    }
    package::bind_graph(staged, *state, after);
    package_routing_change(staged, state);
    staged.routing = state;
    if (staged.access) {
      auto access = std::make_shared<PackageAccessState>(*staged.access);
      auto release = [&](int32_t net) { return releasable[uint32_t(net)] && changed_net[uint32_t(net)]; };
      std::erase_if(access->owned, [&](const auto &entry) { return release(entry.second.net); });
      package_access::RetainedPaths paths(staged);
      paths.initialize();
      for (auto &w : access->witnesses)
        if (release(d->pads()->Get(w.pad)->net())) {
          package_access::Terminal terminal;
          terminal.pad=w.pad;
          const bool found=paths.retained(terminal);
          require(found || final_cleanup, "Cleanup lost a completed-net access witness");
          w.kind = found ? terminal.kind : "uncovered";
          w.target=terminal.target;
          w.plane=terminal.plane;
          w.path.clear();
          for (auto vertex : terminal.path)
            if (vertex<np) w.path.push_back({vertex,{}});
            else w.path.push_back({none,state->copper[vertex-np]});
          w.channel.reset();
          ++released_terminals;
        }
      staged.access = access;
    }
    access_routing_change(staged); // look up every access path again and validate ownership
    staged.global_plan.reset();   // the plan was made for the copper as it was
    state->guide_key.clear();
    state->flags |= PCBDC_ROUTE_RETAINED_SEED;
    Hash key;
    package::text_hash(key, old.evaluation_key);
    package::text_hash(key, "unused-copper-cleanup-v1");
    physical_routing_hash(key, state);
    package::text_hash(key, access_identity(staged));
    state->evaluation_key = key.finish();
    deadline.check();
    candidate = std::move(staged);
  }
  const auto elapsed = [&](auto a, auto b) { return std::chrono::duration<double>(b-a).count(); };
  counts={removed_ids,trimmed_ids,vias,orphan_count,released_terminals,double(length/1e6L)};
  std::ostringstream out;
  out << "{\"status\":\"" << (removed_ids.empty() && trimmed_ids.empty() ? "unchanged" : "cleaned")
      << "\",\"requires_independent_check\":true,\"objects_before\":" << nc
      << ",\"removed_objects\":" << removed_ids.size() << ",\"removed_vias\":" << vias
      << ",\"trimmed_objects\":" << trimmed_ids.size()
      << ",\"removed_length_mm\":" << double(length/1e6L)
      << ",\"orphan_objects\":" << orphan_count << ",\"protected_objects\":" << protected_count
      << ",\"released_access_terminals\":" << released_terminals
      << ",\"final_cleanup\":" << (final_cleanup ? "true" : "false")
      << ",\"contact_edges\":" << contacts.size() << ",\"neighbor_tests\":" << neighbor_tests
      << ",\"graph_s\":" << elapsed(start, graph_end)
      << ",\"prune_s\":" << elapsed(graph_end, prune_end)
      << ",\"commit_s\":" << elapsed(prune_end, Clock::now())
      << ",\"elapsed_s\":" << elapsed(start, Clock::now()) << ",\"removed_indices\":[";
  for (size_t i = 0; i < removed_ids.size(); ++i) out << (i ? "," : "") << removed_ids[i];
  out << "],\"trimmed_indices\":[";
  for (size_t i=0;i<trimmed_ids.size();++i) out << (i ? "," : "") << trimmed_ids[i];
  out << "],\"scope\":\"Exact contact leaves, redundant contained tracks, unanchored islands and contact-preserving end clipping; pad/plane-anchor partitions and package boundaries preserved; final mode retires unused access reservations\"}";
  return out.str();
}

std::string cleanup_copper(Candidate &candidate, double seconds, bool final_cleanup = false) {
  const auto start=std::chrono::steady_clock::now();
  package::Deadline deadline(seconds);
  Candidate staged=candidate;
  require(bool(staged.routing),"Cleanup requires current copper");
  const auto initial=staged.routing->copper.size();
  std::set<uint32_t> owned_terminals;
  if (candidate.access) for (auto [pad,m]:candidate.access->owned) {(void)m;owned_terminals.insert(pad);}
  std::vector<uint32_t> mapping(initial);
  std::iota(mapping.begin(),mapping.end(),0);
  std::set<uint32_t> removed,trimmed;
  std::vector<std::string> reports;
  CleanupCounts total;
  for (unsigned pass=0;;++pass) {
    require(pass<32,"Cleanup did not converge within 32 passes; rolled back");
    CleanupCounts count;
    reports.push_back(cleanup_copper_pass(staged,deadline.remaining(),final_cleanup,count));
    if (count.removed.empty() && count.trimmed.empty()) break;
    for (auto i:count.removed) removed.insert(mapping[i]);
    for (auto i:count.trimmed) trimmed.insert(mapping[i]);
    std::vector<uint32_t> next;
    for (size_t i=0;i<mapping.size();++i)
      if (!std::binary_search(count.removed.begin(),count.removed.end(),uint32_t(i))) next.push_back(mapping[i]);
    mapping=std::move(next);
    total.vias+=count.vias;total.orphan+=count.orphan;total.released+=count.released;
    total.length_mm+=count.length_mm;
  }
  deadline.check();
  const bool changed=!removed.empty() || !trimmed.empty();
  if (changed) candidate=std::move(staged);
  if (candidate.access) for (auto [pad,m]:candidate.access->owned) {(void)m;owned_terminals.erase(pad);}
  for (auto i:removed) trimmed.erase(i);
  const auto elapsed=std::chrono::duration<double>(std::chrono::steady_clock::now()-start).count();
  std::ostringstream out;
  out << "{\"status\":\"" << (changed?"cleaned":"unchanged")
      << "\",\"requires_independent_check\":true,\"objects_before\":" << initial
      << ",\"removed_objects\":" << removed.size() << ",\"trimmed_objects\":" << trimmed.size()
      << ",\"removed_vias\":" << total.vias << ",\"removed_length_mm\":" << total.length_mm
      << ",\"orphan_objects\":" << total.orphan << ",\"released_access_terminals\":" << owned_terminals.size()
      << ",\"final_cleanup\":" << (final_cleanup?"true":"false")
      << ",\"elapsed_s\":" << elapsed << ",\"passes\":[";
  for (size_t i=0;i<reports.size();++i) out << (i?",":"") << reports[i];
  out << "],\"removed_indices\":[";
  bool comma=false;
  for(auto i:removed) {out << (comma?",":"") << i;comma=true;}
  out << "],\"trimmed_indices\":[";comma=false;
  for(auto i:trimmed) {out << (comma?",":"") << i;comma=true;}
  out << "]}";
  return out.str();
}
