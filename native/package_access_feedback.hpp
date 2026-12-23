// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// package_access::feedback(): re-plan access around pads that detailed routing left open.
//
// Not a standalone header. package_access.hpp includes it inside namespace package_access,
// after realize() and before negotiate(); it uses Work, realize and namespace package.
//
// The caller names pads that could not be connected. The function finds which laid escapes
// block those pads (using the exact test's rejection reasons), takes the most frequent blocker
// and the escapes that depend on it, and runs access realization again for that one
// neighbourhood. Only escapes owned by the access state may be removed: the list of failed
// pads says where to look, never what may be deleted.
inline std::string feedback(Candidate &c,const uint32_t *pads,size_t count,
                            double seconds,uint32_t nodes) {
  package::current(c);
  require(c.access && c.access->active,"Access feedback requires live access ownership");
  validate(c,*c.access);
  require(pads && count && count<=c.db->design->pads()->size() && nodes && nodes<=128,
          "Invalid access feedback request");
  package::Deadline deadline(seconds);
  const auto d=c.db->design;
  std::set<uint32_t> requested,scope;
  for(size_t i=0;i<count;++i) {
    require(pads[i]<d->pads()->size() && d->pads()->Get(pads[i])->net()>=0,
            "Invalid failed access terminal");
    requested.insert(pads[i]);
  }
  std::map<CopperKey,uint32_t> owners;
  for(auto [pad,m]:c.access->owned)owners.emplace(copper_key(m),pad);
  std::map<uint32_t,uint64_t> blocked;
  auto reply=[&](const char *status,bool committed,const std::string &extra="") {
    std::ostringstream out;
    out << "{\"geometry_committed\":" << (committed?"true":"false")
        << ",\"status\":\"" << status << "\",\"requested_pads\":[";
    bool first=true;
    for(auto pad:requested) {if(!first)out << ',';first=false;out << pad;}
    out << "],\"scope_pads\":[";first=true;
    for(auto pad:scope) {if(!first)out << ',';first=false;out << pad;}
    out << "],\"generated_blocker_hits\":[";first=true;
    for(auto [pad,hits]:blocked) {
      if(!first)out << ',';
      first=false;
      out << "{\"pad\":" << pad << ",\"exact_rejections\":" << hits << '}';
    }
    out << "],\"scope_basis\":\"exact candidate rejection against current C ownership; one local pair plus shared witness dependencies\""
        << extra << '}';return out.str();
  };
  // Blockers are found by generating the failed pad's choices and reading why the exact test
  // refused them. Nothing here depends on component names, coordinates or layer count.
  Work probe(c,deadline.remaining(),c.repair_contract->board_sha256);
  probe.initialize();
  for(auto pad:requested) {
    Terminal terminal;terminal.pad=pad;probe.generate(terminal);
    for(const auto &failure:terminal.failures)
      if(failure.kind=="copper" && failure.object<c.routing->copper.size()) {
        auto owner=owners.find(copper_key(c.routing->copper[failure.object]));
        if(owner!=owners.end() && owner->second!=pad)++blocked[owner->second];
      }
    deadline.check();
    // One neighbourhood per call. Failures elsewhere on the board are left for the caller
    // to submit in another call, so unrelated regions are never changed together.
    if(!blocked.empty()) {scope.insert(pad);break;}
  }
  if(blocked.empty())return reply("no-generated-access-blocker",false);
  // Start with the escape that blocks most often. Other escapes stay where they are: each
  // refused choice names its own blocker, and removing all of them at once would mix
  // repairs that exclude each other.
  const auto chosen=std::max_element(blocked.begin(),blocked.end(),
      [](const auto &a,const auto &b){return a.second<b.second;});
  scope.insert(chosen->first);
  if(scope.size()>8)return reply("coupled-scope-exceeds-eight-terminals",false);
  // Other pads' access may run through the same escape. Those pads are added to the scope,
  // so that their access is planned again and not silently broken.
  std::set<CopperKey> release;
  bool expanded=true;
  while(expanded) {
    expanded=false;
    for(auto [pad,m]:c.access->owned)if(scope.contains(pad))release.insert(copper_key(m));
    for(const auto &w:c.access->witnesses)
      if(!scope.contains(w.pad))
        for(const auto &node:w.path)
          if(node.copper && release.contains(copper_key(*node.copper))) {
            scope.insert(w.pad);expanded=true;break;
          }
    if(scope.size()>8)return reply("shared-witness-scope-exceeds-eight-terminals",false);
  }
  if(release.empty())return reply("no-current-generated-removal-authority",false);
  PackagePlan boundary;
  boundary.terminals.assign(scope.begin(),scope.end());
  for(auto [pad,m]:c.access->owned)if(scope.contains(pad))boundary.owned.push_back(m);
  // An empty component list makes contacts() report contacts with every pad, including pads
  // of the same package and the pads the escapes start from, and every piece of outside
  // copper they touch, even one that leads to no other pad yet.
  boundary.contacts=package::contacts(c,boundary,deadline);
  std::map<uint32_t,std::vector<Goal>> goals;
  for(const auto &contact:boundary.contacts) {
    auto source=c.pad(contact.terminal);
    pcbdc_point point{};
    if(contact.copper) {
      const auto m=*contact.copper;
      const long double dx=m.x2-m.x1,dy=m.y2-m.y1;
      const auto length=dx*dx+dy*dy;
      const auto t=length?std::clamp(((source.x-m.x1)*dx+(source.y-m.y1)*dy)/length,0.0L,1.0L):0.0L;
      point={std::llround(m.x1+t*dx),std::llround(m.y1+t*dy)};
    } else point=c.pad(contact.pad);
    if(std::abs(point.x-source.x)>3'000'000 || std::abs(point.y-source.y)>3'000'000)
      return reply("retained-contact-outside-local-window",false);
    auto layers=contact.layers & probe.evaluator.signal_layers &
        d->nets()->Get(uint32_t(contact.net))->allowed_layers();
    if(!layers)return reply("retained-contact-needs-unsupported-layer",false);
    auto layer=uint32_t(std::countr_zero(layers));
    if(point.x==source.x && point.y==source.y &&
       (d->pads()->Get(contact.terminal)->copper_layers() & (uint32_t(1)<<layer)))continue;
    goals[contact.terminal].push_back({point,layer});
  }
  const auto before=package::graph(c,*c.routing,deadline);
  Candidate staged=c;
  const auto diagnosis=realize(staged,deadline.remaining(),nullptr,false,nodes,scope,goals);
  for(size_t i=0;i<c.access->witnesses.size();++i)
    require(c.access->witnesses[i].kind=="uncovered" ||
            staged.access->witnesses[i].kind!="uncovered",
            "Access feedback loses a previously covered terminal");
  std::vector<pcbdc_copper> replacement;
  for(auto [pad,m]:staged.access->owned)if(scope.contains(pad))replacement.push_back(m);
  auto after=package::graph(staged,*staged.routing,deadline);
  package::preserve(c,*before,*staged.routing,*after);
  package::verify_contacts(staged,boundary,replacement,*staged.routing,*after);
  validate(staged,*staged.access);
  if(package::keys(staged.routing->copper)==package::keys(c.routing->copper))
    return reply("no-physical-change",false);
  deadline.check();
  const auto extra=",\"removed_owned_records\":"+std::to_string(boundary.owned.size())+
      ",\"replacement_owned_records\":"+std::to_string(replacement.size())+
      ",\"preserved_boundary_contacts\":"+std::to_string(boundary.contacts.size())+
      ",\"diagnosis\":"+diagnosis;
  auto result=reply("exact-boundary-preserving-proposal",true,extra);
  deadline.check();c=std::move(staged);return result;
}
