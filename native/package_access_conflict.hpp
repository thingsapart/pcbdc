// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Two member functions of package_access::Work: re-routing the escapes of pads whose choices
// conflict.
//
// Not a standalone header. package_access.hpp includes it inside the body of struct Work, so
// these functions use the search's evaluator, terminals and helpers directly. Optional: it runs
// only when a conflict search budget (nodes > 0) is requested.
//
// conflict_route(): for one pad, a new choice found by a small maze search in a local window,
// under the constraint that it avoids given pieces of other pads' copper. refine_conflicts():
// for each crowded row of pads of one component, a bounded search in the style of
// conflict-based search: when two pads' choices collide, branch on which of them must avoid the
// other's copper. A solution is accepted only when all pads of the row are laid together and
// legal. The search is conservative and may miss solutions that exist.
std::optional<Choice> conflict_route(Terminal &t,
                                    const std::vector<pcbdc_copper> &avoid,
                                    std::chrono::steady_clock::time_point until) {
  auto &e=evaluator;
  const auto d=c.db->design;
  const auto raw=d->pads()->Get(t.pad);
  const auto net=raw->net();
  const auto allowed=d->nets()->Get(uint32_t(net))->allowed_layers() & e.signal_layers;
  const auto source=c.pad(t.pad);
  const auto count=e.state->copper.size();
  const auto index=e.state->index;
  const auto options=e.options;
  const auto deadline=e.deadline;
  const auto termination=e.state->termination;
  auto restore=[&] {
    e.state->copper.resize(count);e.state->index=index;
    copper_owner.resize(count);e.options=options;e.deadline=deadline;
    e.state->termination=termination;
  };
  ++conflict_reroutes;
  try {
    e.deadline=std::min(until,std::chrono::steady_clock::now()+std::chrono::milliseconds(400));
    for(auto m:avoid) {
      e.state->index.insert(m,uint32_t(e.state->copper.size()));
      e.state->copper.push_back(m);
    }
    // An existing choice that already satisfies every constraint is used before searching.
    for(const auto &choice:t.choices)
      if(meets_boundary(t.pad,choice) && commit(choice,net)) {auto result=choice;restore();return result;}
    std::map<std::tuple<int64_t,int64_t,uint32_t>,pcbdc_copper> tails;
    auto add=[&](pcbdc_copper tail) {
      Choice probe;probe.copper={tail};
      if(outside(t.pad,tail) && commit(probe,net))
        tails.emplace(std::tuple{tail.x1,tail.y1,uint32_t(std::countr_zero(tail.layers))},tail);
    };
    for(const auto &choice:t.choices)if(choice.plane<0)add(choice.channel);
    // The targets are positions only: nothing is taken over from an earlier trial, and the
    // search may put the via anywhere in its local window.
    for(int64_t radius:{800'000,1'600'000,2'400'000})
      for(int direction=0;direction<16;++direction) {
        const double angle=direction*std::acos(-1.0)/8;
        const auto dx=std::cos(angle),dy=std::sin(angle);
        for(uint32_t layer=0;layer<d->layers()->size();++layer)
          if(allowed & (uint32_t(1)<<layer))
            add({source.x+std::llround(radius*dx),source.y+std::llround(radius*dy),
                 source.x+std::llround((radius+600'000)*dx),
                 source.y+std::llround((radius+600'000)*dy),
                 d->nets()->Get(uint32_t(net))->width_nm(),0,net,uint32_t(1)<<layer});
      }
    conflict_targets+=tails.size();
    std::vector<Goal> goals;
    for(const auto &[key,tail]:tails) {
      (void)tail;
      goals.push_back({{std::get<0>(key),std::get<1>(key)},std::get<2>(key)});
    }
    const Bounds window{source.x-3'000'000,source.y-3'000'000,
                        source.x+3'000'000,source.y+3'000'000};
    e.accesses.resize(d->pads()->size());
    for(int64_t grid:{50'000,25'000}) {
      if(goals.empty())break;
      e.options.grid_nm=grid;
      const auto path_start=e.state->copper.size();
      Goal reached{};
      if(e.maze(source,raw->copper_layers() & allowed,goals,allowed,net,t.pad,
                -1,30'000,&window,&reached)) {
        Choice result;
        result.pattern="conflict-local-maze/"+std::to_string(grid);
        result.copper.assign(e.state->copper.begin()+path_start,e.state->copper.end());
        result.channel=tails.at({reached.point.x,reached.point.y,reached.layer});
        result.copper.push_back(result.channel);
        e.state->copper.resize(path_start);
        // Rebuild to remove the maze output before testing the complete path.
        e.state->index=index;
        for(size_t i=count;i<path_start;++i)
          e.state->index.insert(e.state->copper[i],uint32_t(i));
        if(auto goals=required_goals.find(t.pad);goals!=required_goals.end()) {
          bool connected=commit(result,net,true);
          for(auto goal:goals->second) {
            if(!connected)break;
            if(goal.point.x==source.x && goal.point.y==source.y &&
               (raw->copper_layers() & (uint32_t(1)<<goal.layer)))continue;
            std::vector<Goal> target{goal};
            connected=e.patterns(source,raw->copper_layers() & allowed,target,net) ||
                e.maze(source,raw->copper_layers() & allowed,target,allowed,net,t.pad,
                       -1,30'000,&window);
          }
          if(!connected) {restore();return std::nullopt;}
          result.copper.assign(e.state->copper.begin()+path_start,e.state->copper.end());
          // Shared stems and the original channel can recur in several paths.
          // Keep one conductor record and put the channel last for its witness.
          std::set<CopperKey> seen;
          std::erase_if(result.copper,[&](auto m) {
            return copper_key(m)==copper_key(result.channel) || !seen.insert(copper_key(m)).second;
          });
          result.copper.push_back(result.channel);
          e.state->copper.resize(path_start);e.state->index=index;
          for(size_t i=count;i<path_start;++i)e.state->index.insert(e.state->copper[i],uint32_t(i));
        }
        if(commit(result,net)) {
          for(auto m:result.copper)
            result.cost+=m.drill_nm?2'000'000:std::hypot(double(m.x2-m.x1),double(m.y2-m.y1));
          restore();price_guides(result);return result;
        }
      }
    }
  } catch(const Stop &) {++conflict_timeouts;}
    catch(...) {restore();throw;}
  restore();return std::nullopt;
}
void refine_conflicts() {
  using Clock=std::chrono::steady_clock;
  const auto started=Clock::now();
  const auto until=std::min(evaluator.deadline,started+std::chrono::seconds(8));
  const auto d=c.db->design;
  std::map<uint32_t,std::vector<size_t>> banks;
  // Applies to crowded pad rows only, recognised from geometry (never from reference names
  // or pin numbers). Other pads keep the choices they have.
  for(size_t i=0;i<terminals.size();++i) {
    const auto &t=terminals[i];const auto raw=d->pads()->Get(t.pad);
    if(t.kind!="uncovered")continue;
    if(!only_pads.empty()) {banks[none].push_back(i);continue;}
    if(t.choices.empty())continue;
    bool transition=false;
    for(const auto &choice:t.choices)
      for(auto m:choice.copper)transition|=m.drill_nm!=0;
    const auto allowed=d->nets()->Get(uint32_t(raw->net()))->allowed_layers() & evaluator.signal_layers;
    if(!transition && (allowed & ~raw->copper_layers()))banks[raw->component()].push_back(i);
  }
  struct Node {
    std::vector<Choice> paths;
    std::vector<std::vector<pcbdc_copper>> avoid;
    double cost=0;
    uint64_t serial=0;
  };
  uint64_t serial=0;
  for(const auto &[component,members]:banks) {
    if(members.empty() || (only_pads.empty() && members.size()<2) || members.size()>8 || Clock::now()>=until)continue;
    const auto before_nodes=conflict_nodes,before_reroutes=conflict_reroutes;
    bool solved=false;
    Node root;root.avoid.resize(members.size());
    bool root_ready=true;
    for(auto id:members) {
      if(!terminals[id].choices.empty())root.paths.push_back(terminals[id].choices.front());
      else {
        auto path=conflict_route(terminals[id],{},until);
        if(!path) {root_ready=false;break;}
        root.paths.push_back(std::move(*path));
      }
    }
    std::vector<Node> queue;
    if(root_ready)queue.push_back(std::move(root));
    while(!queue.empty() && conflict_nodes-before_nodes<trial_conflict_nodes && Clock::now()<until) {
      auto best=std::min_element(queue.begin(),queue.end(),[](const auto &a,const auto &b) {
        return std::tuple{a.cost,a.serial}<std::tuple{b.cost,b.serial};
      });
      auto node=std::move(*best);queue.erase(best);++conflict_nodes;
      size_t a=0,b=0;pcbdc_copper ma{},mb{};bool found=false;
      for(size_t i=0;i<members.size() && !found;++i)
        for(size_t j=0;j<i && !found;++j)
          for(auto x:node.paths[i].copper) {
            for(auto y:node.paths[j].copper)
              if(copper_conflict(*c.db,x,y)) {a=i;b=j;ma=x;mb=y;found=true;break;}
            if(found)break;
          }
      if(!found) {
        // Publish only complete bank solutions, replaying all members together.
        const auto count=evaluator.state->copper.size();const auto index=evaluator.state->index;
        try {
          for(size_t i=0;i<members.size();++i)
            require(commit(node.paths[i],d->pads()->Get(terminals[members[i]].pad)->net(),true),
                    "Conflict bank failed exact joint replay");
        } catch(...) {
          evaluator.state->copper.resize(count);evaluator.state->index=index;
          copper_owner.resize(count);throw;
        }
        evaluator.state->copper.resize(count);evaluator.state->index=index;copper_owner.resize(count);
        for(size_t i=0;i<members.size();++i) {
          auto &choices=terminals[members[i]].choices;
          choices.insert(choices.begin(),std::move(node.paths[i]));
        }
        ++conflict_solutions;solved=true;break;
      }
      for(auto [id,blocker]:{std::pair{a,mb},std::pair{b,ma}}) {
        if(Clock::now()>=until)break;
        auto child=node;child.avoid[id].push_back(blocker);
        auto path=conflict_route(terminals[members[id]],child.avoid[id],until);
        if(!path)continue;
        child.paths[id]=std::move(*path);child.cost=0;child.serial=++serial;
        for(const auto &p:child.paths)child.cost+=p.cost;
        queue.push_back(std::move(child));
      }
    }
    std::ostringstream record;
    record << "{\"component\":" << component << ",\"pads\":[";
    for(size_t i=0;i<members.size();++i) {if(i)record << ',';record << terminals[members[i]].pad;}
    record << "],\"nodes\":" << conflict_nodes-before_nodes
           << ",\"reroutes\":" << conflict_reroutes-before_reroutes
           << ",\"status\":\"" << (solved?"complete-exact-pattern":Clock::now()>=until?"time-limit":queue.empty()?"conservative-branches-exhausted":"node-limit") << "\"}";
    conflict_banks.push_back(record.str());
  }
  conflict_seconds=std::chrono::duration<double>(Clock::now()-started).count();
}
