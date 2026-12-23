// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// Local repair: joining two copper groups of one net inside a small window (pcbdc_local_repair).
//
// Not a standalone header. router.cpp includes it after polish.hpp, inside namespace
// pcbdc::native; it uses Evaluator, audit_connectivity, the repair contract and namespace package.
//
// The two pads' groups are joined by direct shapes or a maze search. When other nets are in the
// way and rip-up is allowed, the parts of those nets that lie inside the window are removed,
// the target is routed, and the removed nets are routed again. Each attempt runs on a private
// Evaluator. Copper outside the window is never touched, and every pad group, every plane
// anchor and every piece cut at the window edge must be connected afterwards as before;
// otherwise the attempt is dropped.
//
// Parts: local_detail (inside, clip: a track cut to the window; ports: points of a copper group
// to start from or arrive at; join: connect two groups); local_repair (the transaction).
namespace local_detail {
inline bool inside(pcbdc_point p,const Bounds &w) {
  return p.x>=w.x1 && p.x<=w.x2 && p.y>=w.y1 && p.y<=w.y2;
}
inline std::optional<std::pair<pcbdc_point,pcbdc_point>> clip(pcbdc_copper m,const Bounds &w) {
  long double lo=0,hi=1;
  auto axis=[&](int64_t a,int64_t b,int64_t low,int64_t high) {
    if(a==b)return a>=low && a<=high;
    auto t0=(static_cast<long double>(low)-a)/(b-a),t1=(static_cast<long double>(high)-a)/(b-a);
    if(t0>t1)std::swap(t0,t1);
    lo=std::max(lo,t0);hi=std::min(hi,t1);return lo<hi;
  };
  if(!axis(m.x1,m.x2,w.x1,w.x2)||!axis(m.y1,m.y2,w.y1,w.y2))return {};
  auto at=[&](long double t){return pcbdc_point{m.x1+std::llround(t*(m.x2-m.x1)),m.y1+std::llround(t*(m.y2-m.y1))};};
  return std::pair{at(lo),at(hi)};
}
inline std::vector<Goal> ports(const Evaluator &e,const Connectivity &g,uint32_t component,
                                uint32_t allowed,const Bounds &window) {
  const auto d=e.candidate.db->design;const auto np=d->pads()->size();
  std::vector<Goal> result;
  auto add=[&](pcbdc_point p,uint32_t layers) {
    if(!inside(p,window))return;
    for(uint32_t l=0;l<d->layers()->size();++l)
      if(layers&allowed&(1u<<l))result.push_back({p,l});
  };
  for(uint32_t p=0;p<np;++p)if(g.components[p]==component)
    add(e.candidate.pad(p),d->pads()->Get(p)->copper_layers());
  for(uint32_t i=0;i<e.state->copper.size();++i)if(g.components[np+i]==component) {
    auto m=e.state->copper[i];auto part=clip(m,window);
    if(m.drill_nm){add({m.x1,m.y1},m.layers);continue;}
    if(!part)continue;
    auto [a,b]=*part;
    auto n=std::max<int64_t>(1,(std::max(std::abs(b.x-a.x),std::abs(b.y-a.y))+499999)/500000);
    for(int64_t j=0;j<=n;++j)add({a.x+(b.x-a.x)*j/n,a.y+(b.y-a.y)*j/n},m.layers);
  }
  std::sort(result.begin(),result.end(),[](auto a,auto b){return std::tie(a.layer,a.point.x,a.point.y)<std::tie(b.layer,b.point.x,b.point.y);});
  result.erase(std::unique(result.begin(),result.end(),[](auto a,auto b){return a.layer==b.layer && a.point.x==b.point.x && a.point.y==b.point.y;}),result.end());
  require(result.size()<=8192,"Local boundary port budget exceeded");
  return result;
}
inline bool join(Evaluator &e,const Connectivity &g,uint32_t ca,uint32_t cb,
                 uint32_t pad,const Bounds &window,uint64_t work) {
  if(ca==cb)return true;
  auto d=e.candidate.db->design;auto net=d->pads()->Get(pad)->net();
  auto allowed=d->nets()->Get(uint32_t(net))->allowed_layers()&e.signal_layers;
  auto from=ports(e,g,ca,allowed,window),to=ports(e,g,cb,allowed,window);
  if(from.empty()||to.empty()){e.maze_outcome="no-component-boundary-port";return false;}
  struct Pair {double distance;size_t a,b;};std::vector<Pair> pairs;
  for(size_t a=0;a<from.size();++a) {
    e.budget();
    for(size_t b=0;b<to.size();++b)if(from[a].layer==to[b].layer) {
      Pair pair{std::hypot(double(from[a].point.x-to[b].point.x),double(from[a].point.y-to[b].point.y)),a,b};
      if(pairs.size()<32)pairs.push_back(pair);
      else {auto worst=std::max_element(pairs.begin(),pairs.end(),[](auto x,auto y){return x.distance<y.distance;});if(pair.distance<worst->distance)*worst=pair;}
    }
  }
  std::stable_sort(pairs.begin(),pairs.end(),[](auto a,auto b){return a.distance<b.distance;});
  for(size_t k=0;k<std::min<size_t>(32,pairs.size());++k) {
    auto a=from[pairs[k].a],b=to[pairs[k].b];
    if(e.patterns(a.point,1u<<a.layer,{b},net))return true;
    // Direct shapes with up to three bends are tried before the maze search.
    for(int64_t offset:{-2'000'000,-1'000'000,-500'000,0,500'000,1'000'000,2'000'000})
      for(int direction=0;direction<2;++direction) {
        auto x=(a.point.x+b.point.x)/2+offset,y=(a.point.y+b.point.y)/2+offset;
        pcbdc_point p=direction?pcbdc_point{a.point.x,y}:pcbdc_point{x,a.point.y};
        pcbdc_point q=direction?pcbdc_point{b.point.x,y}:pcbdc_point{x,b.point.y};
        e.budget();++e.state->patterns;
        if(inside(p,window)&&inside(q,window)&&e.commit({a,{p,a.layer},{q,a.layer},b},net))return true;
      }
  }
  e.accesses[pad].clear();
  // The search starts from several points at once. Each starting point lies on the routing
  // grid and has a tested connection to the real copper of the source group, so starting
  // points that are off the grid are not lost.
  for(auto p:from) {
    auto gx=int64_t(std::floor(double(p.point.x)/e.options.grid_nm)),gy=int64_t(std::floor(double(p.point.y)/e.options.grid_nm));
    for(int x=0;x<2;++x)for(int y=0;y<2;++y) {
      pcbdc_point q{(gx+x)*e.options.grid_nm,(gy+y)*e.options.grid_nm};
      if(inside(q,window)&&e.trace(p.point,q,p.layer,net))
        e.accesses[pad].push_back({{p,{q,p.layer}},std::hypot(double(q.x-p.point.x),double(q.y-p.point.y))});
    }
  }
  return e.maze(from.front().point,1u<<from.front().layer,to,allowed,net,pad,-1,work,&window);
}
}

std::string local_repair(Candidate &candidate,pcbdc_route_options options,uint32_t a,
                        uint32_t b,int64_t radius,uint32_t ripup) {
  using Clock=std::chrono::steady_clock;const auto started=Clock::now();
  package::Deadline deadline(options.seconds);
  const auto d=candidate.db->design;const auto np=d->pads()->size();
  require(a<np&&b<np&&a!=b&&d->pads()->Get(a)->net()>=0&&d->pads()->Get(a)->net()==d->pads()->Get(b)->net(),"Invalid local repair terminals");
  require(radius>=500000&&radius<=10000000&&ripup<=1,"Invalid local repair scope");
  require(candidate.repair_contract && candidate.routing && candidate.routing->evaluator_key==PCBDC_BUILD_FINGERPRINT,"Local repair requires current checked seed");
  validate_repair_contract(candidate,*candidate.repair_contract);
  auto before=package::graph(candidate,*candidate.routing,deadline);
  if(before->components[a]==before->components[b])
    return "{\"status\":\"already-connected\",\"geometry_committed\":false,\"attempts\":[]}";
  const auto target=uint32_t(d->pads()->Get(a)->net());
  auto pa=candidate.pad(a),pb=candidate.pad(b);
  Bounds corridor{std::min(pa.x,pb.x)-3'000'000,std::min(pa.y,pb.y)-3'000'000,std::max(pa.x,pb.x)+3'000'000,std::max(pa.y,pb.y)+3'000'000};
  Bounds region{pa.x-radius,pa.y-radius,pa.x+radius,pa.y+radius};
  auto planes=declared_plane_nets(*candidate.db);
  std::set<CopperKey> protected_keys;
  if(candidate.packages)for(auto &p:candidate.packages->plans)if(p.active) {
    for(auto m:p.owned)protected_keys.insert(copper_key(m));
    for(auto &c:p.contacts)if(c.copper)protected_keys.insert(copper_key(*c.copper));
  }
  struct Task {std::vector<uint32_t> nets;std::vector<Goal> escape;};
  std::vector<Task> tasks(1);
  std::vector<std::string> records;
  uint64_t expansions=0,predicates=0;bool committed=false;
  std::string stop="no-improvement";
  try {
    for(size_t attempt=0;attempt<tasks.size();++attempt) {
      deadline.check();
      if(expansions>=options.expansion_budget||predicates>=options.predicate_budget){stop="global-work-limit";break;}
      const auto task=tasks[attempt];const auto &rips=task.nets;
      std::vector<pcbdc_copper> kept;
      // Pieces cut at the window edge are remembered by their index in the copper list.
      // Routing only appends to that list, so the indexes stay valid.
      std::map<uint32_t,std::vector<uint32_t>> obligations;
      for(uint32_t p=0;p<np;++p)if(d->pads()->Get(p)->net()>=0)obligations[before->components[p]].push_back(p);
      uint32_t removed=0;
      for(uint32_t i=0;i<candidate.routing->copper.size();++i) {
        auto m=candidate.routing->copper[i];
        auto keep=[&](pcbdc_copper metal){obligations[before->components[np+i]].push_back(np+uint32_t(kept.size()));kept.push_back(metal);};
        if(std::find(rips.begin(),rips.end(),uint32_t(m.net))==rips.end()||protected_keys.contains(copper_key(m))) {keep(m);continue;}
        if(m.drill_nm) {
          Bounds inner{region.x1+m.width_nm/2,region.y1+m.width_nm/2,region.x2-m.width_nm/2,region.y2-m.width_nm/2};
          if(local_detail::inside({m.x1,m.y1},inner))++removed;else keep(m);continue;
        }
        auto part=local_detail::clip(m,region);if(!part){keep(m);continue;}
        auto [p,q]=*part;
        if(p.x==q.x&&p.y==q.y){keep(m);continue;}
        ++removed;
        if(p.x!=m.x1||p.y!=m.y1){auto n=m;n.x2=p.x;n.y2=p.y;keep(n);}
        if(q.x!=m.x2||q.y!=m.y2){auto n=m;n.x1=q.x;n.y1=q.y;keep(n);}
      }
      if(attempt&&!removed)continue;
      Candidate source=candidate;source.repair_contract.reset();source.global_plan.reset();
      source.routing=package::geometry_state(candidate,kept,"local-repair-scratch");
      auto policy=options;policy.seconds=deadline.remaining();policy.expansion_budget-=expansions;policy.predicate_budget-=predicates;
      Evaluator e(source,policy,PCBDC_ROUTE_FRESH);
      e.state->copper=kept;e.state->index=source.routing->index;
      e.accesses.resize(np);e.explain_rejection=true;
      bool ok=false;std::string reason;
      try {
        auto graph=audit_connectivity(source,*e.state,false);require(graph->verified,"Local contact audit incomplete");
        const auto slice=std::min<uint64_t>(policy.expansion_budget,200000);
        ok=task.escape.empty()?local_detail::join(e,*graph,graph->components[a],graph->components[b],a,corridor,slice):e.commit(task.escape,int32_t(target));
        reason=ok?(task.escape.empty()?"target-connected":"target-access-reserved"):e.maze_outcome;
        if(ok)graph=audit_connectivity(source,*e.state,false);
        if(ok)for(const auto &[old,vertices]:obligations) {
          (void)old;
          require(graph->verified,"Local boundary audit incomplete");
          auto anchor=vertices.front();
          for(auto v:vertices)if(graph->components[anchor]!=graph->components[v]) {
            int32_t net=anchor<np?d->pads()->Get(anchor)->net():e.state->copper[anchor-np].net;
            auto first=candidate.db->net_offsets[uint32_t(net)];
            auto pad=candidate.db->net_pads[first];
            if(!local_detail::join(e,*graph,graph->components[anchor],graph->components[v],pad,region,slice)) {ok=false;reason="boundary-repair-failed";break;}
            graph=audit_connectivity(source,*e.state,false);require(graph->verified,"Local boundary audit incomplete");
          }
          if(!ok)break;
        }
        if(ok && !task.escape.empty()) {
          graph=audit_connectivity(source,*e.state,false);
          ok=local_detail::join(e,*graph,graph->components[a],graph->components[b],a,corridor,slice);
          reason=ok?"joint-access-and-boundaries-connected":"reserved-access-corridor-failed";
        }
        if(ok) {
          auto after=audit_connectivity(source,*e.state,false);require(after->verified,"Local final audit incomplete");
          package::preserve(candidate,*before,*e.state,*after);
          require(after->components[a]==after->components[b],"Local target not joined");
          for(auto &[old,vertices]:obligations)for(auto v:vertices)
            require(after->components[v]==after->components[vertices.front()],"Local outside partition split");
          Candidate staged=candidate;
          auto state=package::geometry_state(candidate,e.state->copper,"local-fragment-repair");
          package::bind_graph(staged,*state,after);package_routing_change(staged,state);staged.routing=state;
          if(staged.access && !rips.empty()) {
            auto access=std::make_shared<PackageAccessState>(*staged.access);
            auto changed=[&](int32_t n){return std::find(rips.begin(),rips.end(),uint32_t(n))!=rips.end();};
            std::erase_if(access->owned,[&](auto &entry){return changed(entry.second.net);});
            package_access::RetainedPaths paths(staged);paths.initialize();
            for(auto &w:access->witnesses)if(changed(d->pads()->Get(w.pad)->net())) {
              package_access::Terminal terminal;terminal.pad=w.pad;
              bool found=paths.retained(terminal);
              require(found||w.kind=="uncovered","Local repair lost an access witness");
              w.kind=found?terminal.kind:"uncovered";w.target=terminal.target;w.plane=terminal.plane;w.path.clear();w.channel.reset();
              for(auto v:terminal.path)if(v<np)w.path.push_back({v,{}});else w.path.push_back({none,state->copper[v-np]});
            }
            staged.access=access;
          }
          access_routing_change(staged);staged.global_plan.reset();state->guide_key.clear();
          deadline.check();candidate=std::move(staged);committed=true;stop="connected";
        }
      } catch(const Stop &) {reason=e.maze_outcome;}
      // When routing the target first takes a neighbour's only way out, the order is
      // changed: reserve an access for the target, route the neighbours again, then join
      // the target. Each such attempt still runs on its own private state.
      if(!committed && attempt && task.escape.empty()) {
        e.state->copper=kept;e.state->index=source.routing->index;e.goal_graph.reset();
        auto allowed=d->nets()->Get(target)->allowed_layers()&e.signal_layers;
        auto source_layers=d->pads()->Get(a)->copper_layers()&allowed;
        std::set<std::pair<int64_t,int64_t>> sampled;
        try {
          for(int64_t distance:{500000,750000,1000000,1500000,2000000,3000000})
            for(unsigned direction=0;direction<16;++direction) {
              const double angle=direction*3.14159265358979323846/8;
              pcbdc_point p{std::llround((pa.x+distance*std::cos(angle))/options.grid_nm)*options.grid_nm,
                         std::llround((pa.y+distance*std::sin(angle))/options.grid_nm)*options.grid_nm};
              if(!local_detail::inside(p,region)||!sampled.insert({p.x,p.y}).second)continue;
              for(uint32_t l=0;l<d->layers()->size();++l)if(source_layers&(1u<<l))
                if(e.trace(pa,p,l,int32_t(target))&&e.via(p,int32_t(target))) {
                  for(uint32_t other=0;other<d->layers()->size();++other)if(other!=l&&(allowed&(1u<<other))) {
                    tasks.push_back({rips,{{pa,l},{p,l},{p,other}}});break;
                  }
                }
            }
        } catch(const Stop &) {}
      }
      expansions+=e.state->expansions;predicates+=e.state->predicates;
      std::ostringstream row;row<<"{\"attempt\":"<<attempt<<",\"reserved_access\":"<<(task.escape.empty()?"false":"true")<<",\"removed_or_clipped\":"<<removed<<",\"reason\":\""<<reason<<"\",\"expansions\":"<<e.state->expansions<<",\"predicates\":"<<e.state->predicates<<",\"ripped_nets\":[";
      for(size_t i=0;i<rips.size();++i)row<<(i?",":"")<<rips[i];
      row<<"],\"blocker_nets\":[";bool comma=false;
      for(uint32_t n=0;n<e.blockers.size();++n)if(e.blockers[n]){row<<(comma?",":"")<<"{\"net\":"<<n<<",\"hits\":"<<e.blockers[n]<<"}";comma=true;}
      row<<"]}";records.push_back(row.str());
      if(committed)break;
      if(attempt==0 && ripup) {
        std::vector<uint32_t> nets;
        for(uint32_t n=0;n<e.blockers.size();++n)if(n!=target&&!planes[n]&&e.blockers[n])nets.push_back(n);
        std::stable_sort(nets.begin(),nets.end(),[&](auto x,auto y){return e.blockers[x]>e.blockers[y];});
        if(nets.size()>3)nets.resize(3);
        for(uint32_t bits=1;bits<(1u<<nets.size());++bits){std::vector<uint32_t> ns;for(size_t i=0;i<nets.size();++i)if(bits&(1u<<i))ns.push_back(nets[i]);tasks.push_back({std::move(ns),{}});}
      }
    }
  } catch(const package::Deadline::Exhausted &) {stop="deadline-rolled-back";}
  std::ostringstream out;out<<"{\"status\":\""<<stop<<"\",\"geometry_committed\":"<<(committed?"true":"false")<<",\"requires_independent_check\":true,\"expansions\":"<<expansions<<",\"predicates\":"<<predicates<<",\"elapsed_s\":"<<std::chrono::duration<double>(Clock::now()-started).count()<<",\"attempts\":[";
  for(size_t i=0;i<records.size();++i)out<<(i?",":"")<<records[i];
  out<<"]}";return out.str();
}
