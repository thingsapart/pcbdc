// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// Polish: the final shaping of routed copper.
//
// Not a standalone header. router.cpp includes it after cleanup.hpp, inside namespace
// pcbdc::native; it uses Evaluator (for the exact clearance test), audit_connectivity,
// namespace package and the access hooks.
//
// polish_copper is a single function of about 1,600 lines (the rails steps 2r are named lambdas).
// It works on a private list of copper, tests every new piece with Evaluator::clear, and at the
// end audits the result and replaces the candidate's routing only if every pad group is still
// connected. Its steps:
//   0.  authored copper: lay the tracks and vias a board declares for its placement cells
//   1.  straighten: a run of same-width tracks through plain two-track joints becomes one
//       segment in one of the eight directions, or two segments with one bend
//   1b. pairs: split the wide trace of a differential pair into its two tracks
//   1c. length match: add bumps to the shorter net of a pair
//   2.  widen: tracks below the net's preferred width are widened wherever the clearance test
//       allows, bisecting so that only the blocked part (normally the pad end) stays narrow
//   2r. rails (option POLISH_RAILS=1, replaces 2 for octilinear tracks of power nets): tidy, then
//       twice: shift runs sideways before narrowing (A; a blocked stretch alone moves over, F),
//       one neck per obstacle (B), tidy (C: straighten again, align junction jogs, remove pieces
//       under 0.3 mm). Branches to RAIL_LIGHT_PADS stay narrow (E).
//   2b. upsize: replace vias of power nets by the larger size their current calls for
//   3.  stitch: give a via that carries a wide track parallel vias next to it
//   then verify and store.
// Existing vias (except in 2b), copper owned by a package plan and plane anchors are never moved.
std::string polish_copper(Candidate &candidate, double seconds) {
  using Clock = std::chrono::steady_clock;
  const auto start = Clock::now();
  package::Deadline deadline(seconds);
  require(candidate.routing &&
              candidate.routing->pose_digest == candidate.pose_digest() &&
              candidate.routing->evaluator_key == PCBDC_BUILD_FINGERPRINT,
          "Polish requires current exact copper");
  access_validate(candidate);
  const auto &old = *candidate.routing;
  const auto d = candidate.db->design;
  const auto rules = d->rules(); (void)rules;
  const auto np = d->pads()->size(), nc = uint32_t(old.copper.size());
  std::vector<std::pair<uint32_t, uint32_t>> contacts;
  auto before = audit_connectivity(candidate, old, false, nullptr, &contacts, true);
  require(before->verified, "Polish contact graph incomplete; no changes made");
  std::vector<std::vector<uint32_t>> edges(size_t(np) + nc);
  for (auto [a, b] : contacts) {
    edges[a].push_back(b);
    edges[b].push_back(a);
  }
  auto planes = declared_plane_nets(*candidate.db);
  std::vector<uint32_t> plane_layers(planes.size());
  for (auto plane : *d->planes()) plane_layers[plane->net()] |= uint32_t(1) << plane->layer();
  std::set<CopperKey> protected_keys;
  if (candidate.packages)
    for (const auto &plan : candidate.packages->plans)
      if (plan.active) {
        for (auto m : plan.owned) protected_keys.insert(copper_key(m));
        for (const auto &contact : plan.contacts)
          if (contact.copper) protected_keys.insert(copper_key(*contact.copper));
      }
  Candidate probe = candidate;
  probe.repair_contract.reset();
  Evaluator e(probe, {100'000'000, 1'000'000'000, seconds, 50'000, 0, 2'000'000, 0, 0, 0, 0, 0, 0}, 0);
  e.state->copper = old.copper;
  e.state->index = old.index;
  e.copper_enabled.assign(nc, 1);
  std::vector<pcbdc_copper> all = old.copper;
  std::vector<uint8_t> dead(nc, 0), changed_net(planes.size(), 0);
  // Helpers used by every step: kill removes a piece, put adds one, movable says whether a
  // piece may be changed at all.
  auto kill = [&](uint32_t i) {
    dead[i] = 1;
    e.copper_enabled[i] = 0;
    changed_net[uint32_t(all[i].net)] = 1;
  };
  auto put = [&](pcbdc_copper m) {
    const auto id = uint32_t(all.size());
    all.push_back(m);
    dead.push_back(0);
    e.state->index.insert(m, id);
    e.state->copper.push_back(m);
    e.copper_enabled.push_back(1);
    changed_net[uint32_t(m.net)] = 1;
  };
  auto movable = [&](uint32_t i) {
    const auto &m = all[i];
    return !dead[i] && !m.drill_nm && (m.x1 != m.x2 || m.y1 != m.y2) &&
           !(planes[uint32_t(m.net)] && (m.layers & plane_layers[uint32_t(m.net)])) &&
           !protected_keys.contains(copper_key(m));
  };
  auto length = [](pcbdc_point a, pcbdc_point b) { return std::hypot(double(b.x - a.x), double(b.y - a.y)); };
  auto octilinear = [](pcbdc_point a, pcbdc_point b) {
    const auto dx = std::llabs(b.x - a.x), dy = std::llabs(b.y - a.y);
    return !dx || !dy || dx == dy;
  };
  uint32_t straightened = 0, runs = 0, widened = 0, necks = 0, stitched = 0, pairs_split = 0, pairs_refused = 0;
  uint32_t upsized = 0, upsized_partly = 0, upsize_blocked = 0;
  double pair_mm = 0, pair_match_mm = 0;
  uint32_t pairs_matched = 0, pair_match_refused = 0;
  std::vector<uint8_t> pair_net(d->nets()->size(), 0);
  double widened_mm = 0, narrow_mm = 0;
  bool truncated = false;
  // ---- Step 0: authored copper ----
  // Option AUTHOR_COPPER = "net|layer|width_nm|x1|y1|x2|y2;..." in board coordinates; a via is
  // "net|via|diameter_nm|x|y|drill_nm"): tracks and vias a board declares as part of a placement cell
  // (Board.cell tracks=/vias=), laid by the Python flow right after placement. Each piece is checked exactly; a
  // piece that is not clear is skipped and counted. With option AUTHOR_ONLY set, nothing else in this pass runs.
  uint32_t authored = 0, authored_refused = 0;
  const bool author_only = pcbdc::option("AUTHOR_ONLY") != nullptr;
  if (const char *spec = pcbdc::option("AUTHOR_COPPER"); spec && *spec) {
    const std::string text = spec;
    size_t from = 0;
    while (from < text.size()) {
      const auto stop = text.find(';', from);
      const auto item = text.substr(from, stop == std::string::npos ? std::string::npos : stop - from);
      from = stop == std::string::npos ? text.size() : stop + 1;
      std::vector<std::string> field;
      for (size_t a = 0; a <= item.size();) {
        const auto b = item.find('|', a);
        field.push_back(item.substr(a, b == std::string::npos ? std::string::npos : b - a));
        if (b == std::string::npos) break;
        a = b + 1;
      }
      if (field.size() < 6) continue;
      int32_t net = -1;
      for (uint32_t n = 0; n < d->nets()->size(); ++n)
        if (d->nets()->Get(n)->name()->str() == field[0]) net = int32_t(n);
      if (net < 0) continue;
      bool ok = false;
      const bool explain_before = e.explain_rejection;
      e.explain_rejection = true;
      try {
        if (field[1] == "via") {
          const pcbdc_point c{std::atoll(field[3].c_str()), std::atoll(field[4].c_str())};
          const int64_t diameter = std::atoll(field[2].c_str()), drill = std::atoll(field[5].c_str());
          ok = e.clear(c, c, e.full_layers, diameter, net, drill);
          if (ok) put({c.x, c.y, c.x, c.y, diameter, drill, net, e.full_layers});
        } else if (field.size() >= 7) {
          uint32_t layer = UINT32_MAX;
          for (uint32_t l = 0; l < d->layers()->size(); ++l)
            if (d->layers()->Get(l)->name()->str() == field[1]) layer = l;
          const pcbdc_point a{std::atoll(field[3].c_str()), std::atoll(field[4].c_str())}, b{std::atoll(field[5].c_str()), std::atoll(field[6].c_str())};
          const int64_t width = std::atoll(field[2].c_str());
          if (layer != UINT32_MAX && width > 0 && (a.x != b.x || a.y != b.y)) {
            ok = e.clear(a, b, uint32_t(1) << layer, width, net);
            if (ok) put({a.x, a.y, b.x, b.y, width, 0, net, uint32_t(1) << layer});
          }
        }
      } catch (const Stop &) {
      }
      e.explain_rejection = explain_before;
      if (ok) ++authored;
      else {
        ++authored_refused;
        std::string what = e.rejection_kind ? e.rejection_kind : "?";
        if (e.rejection_kind && std::string(e.rejection_kind) == "copper" && e.rejection_object < e.state->copper.size())
          what += " of " + d->nets()->Get(uint32_t(e.state->copper[e.rejection_object].net))->name()->str();
        else if (e.rejection_kind && std::string(e.rejection_kind) == "pad" && e.rejection_object < d->pads()->size())
          what += " " + d->components()->Get(uint32_t(d->pads()->Get(e.rejection_object)->component()))->reference()->str() + "." +
                  d->pads()->Get(e.rejection_object)->number()->str();
        std::fprintf(stderr, "authored copper refused: %s (blocked by %s)\n", item.c_str(), what.c_str());
      }
    }
  }
  // Option POLISH_RAILS=1 (unset or "0": off) switches step 2 to the rails steps (2r) for nets whose
  // preferred width is above their width; their counters go into the report only when it is on.
  const bool polish_rails = [] { const char *v = pcbdc::option("POLISH_RAILS"); return v && *v && std::string(v) != "0"; }();
  std::vector<uint8_t> rail_net(d->nets()->size(), 0);
  uint32_t shifted_runs = 0, shifted_stretches = 0, necks_merged = 0, junctions_aligned = 0, short_removed = 0;
  double shifted_mm = 0, light_mm = 0;
  try {
    if (author_only) throw Stop();
    // Option PAIR_ONLY: this pass handles the pairs alone (straighten their nets, split the wide run, stop);
    // the Python flow uses it when it routes pairs before everything else. Option PAIR_SPLIT_OFF: later
    // passes on a board whose pairs are already laid keep the pair nets' widths and split nothing (another
    // wide run of net A would be split with no net B left to join to it).
    const bool pair_only = pcbdc::option("PAIR_ONLY") != nullptr, pair_split_off = pcbdc::option("PAIR_SPLIT_OFF") != nullptr;
    if (const char *spec = pcbdc::option("PAIRS")) {
      const std::string text = std::string(";") + spec;
      for (uint32_t n = 0; n < d->nets()->size(); ++n) {
        const auto name = d->nets()->Get(n)->name()->str();
        if (text.find(";" + name + "|") != std::string::npos || text.find("|" + name + "|") != std::string::npos) pair_net[n] = 1;
      }
    }
    // ---- Step 1: straighten ----
    using EndKey = std::tuple<int32_t, uint32_t, int64_t, int64_t>;
    std::map<EndKey, std::vector<uint32_t>> ends;
    for (uint32_t i = 0; i < nc; ++i)
      if (movable(i) && (!pair_only || pair_net[uint32_t(all[i].net)]) && !(pair_split_off && pair_net[uint32_t(all[i].net)])) {   // laid pairs keep their shape
        const auto &m = all[i];
        ends[{m.net, m.layers, m.x1, m.y1}].push_back(i);
        ends[{m.net, m.layers, m.x2, m.y2}].push_back(i);
      }
    auto next = [&](uint32_t t, pcbdc_point p) {
      const auto &m = all[t];
      auto it = ends.find({m.net, m.layers, p.x, p.y});
      if (it == ends.end() || it->second.size() != 2) return none;
      const auto o = it->second[0] == t ? it->second[1] : it->second[0];
      return o == t || all[o].width_nm != m.width_nm ? none : o;
    };
    auto far = [&](uint32_t t, pcbdc_point p) {
      const auto &m = all[t];
      return m.x1 == p.x && m.y1 == p.y ? pcbdc_point{m.x2, m.y2} : pcbdc_point{m.x1, m.y1};
    };
    auto touches = [&](uint32_t n, pcbdc_point p, const pcbdc_copper &m) {
      const pcbdc_copper point{p.x, p.y, p.x, p.y, m.width_nm, 0, m.net, m.layers};
      return n < np ? copper_pad_contact(candidate, n, point) : copper_contact(point, old.copper[n - np]);
    };
    std::vector<uint8_t> visited(nc, 0);
    std::vector<uint32_t> in_chain(nc, 0);
    for (uint32_t seed = 0; seed < nc; ++seed) {
      if (visited[seed] || !movable(seed)) continue;
      deadline.check();
      uint32_t t = seed;
      pcbdc_point p{all[seed].x1, all[seed].y1};
      for (uint32_t steps = 0; steps < nc; ++steps) {
        const auto o = next(t, p);
        if (o == none || o == seed || visited[o]) break;
        p = far(o, p);
        t = o;
      }
      std::vector<pcbdc_point> pts{p};
      std::vector<uint32_t> trk;
      for (;;) {
        visited[t] = 1;
        trk.push_back(t);
        p = far(t, p);
        pts.push_back(p);
        const auto o = next(t, p);
        if (o == none || visited[o]) break;
        t = o;
      }
      const auto k = trk.size();
      if (k < 2) continue;
      for (auto member : trk) in_chain[member] = seed + 1;
      std::vector<uint8_t> ok_a(k, 1), ok_b(k, 1);
      std::vector<uint32_t> busy(k + 1, 0);
      std::vector<double> along(k + 1, 0);
      for (size_t s = 0; s < k; ++s) {
        bool any = false;
        for (auto n : edges[np + trk[s]]) {
          // Short staircase steps overlap their second neighbours; any member
          // of this chain stays joined to the run's ends through the chain.
          if (n >= np && in_chain[n - np] == seed + 1) continue;
          any = true;
          if (!touches(n, pts[s], all[trk[s]])) ok_a[s] = 0;
          if (!touches(n, pts[s + 1], all[trk[s]])) ok_b[s] = 0;
        }
        busy[s + 1] = busy[s] + any;
        along[s + 1] = along[s] + length(pts[s], pts[s + 1]);
      }
      const auto proto = all[trk[0]];
      for (size_t i = 0; i + 1 < k;) {
        bool done = false;
        for (size_t j = std::min(k - 1, i + 48); ok_a[i] && j > i && !done; --j) {
          if (!ok_b[j] || busy[j] != busy[i + 1]) continue;
          const auto a = pts[i], b = pts[j + 1];
          if (a.x == b.x && a.y == b.y) continue;
          const auto dx = b.x - a.x, dy = b.y - a.y;
          std::vector<std::vector<pcbdc_point>> options;
          if (octilinear(a, b))
            options.push_back({a, b});
          else {
            const auto m = std::min(std::llabs(dx), std::llabs(dy));
            const int64_t sx = dx < 0 ? -1 : 1, sy = dy < 0 ? -1 : 1;
            options.push_back({a, {a.x + sx * m, a.y + sy * m}, b});
            options.push_back({a, {b.x - sx * m, b.y - sy * m}, b});
          }
          for (const auto &r : options) {
            if (r.size() - 1 >= j - i + 1) continue;
            double fresh = 0;
            for (size_t q = 1; q < r.size(); ++q) fresh += length(r[q - 1], r[q]);
            if (fresh > (along[j + 1] - along[i]) * 1.02 + 1000) continue;
            auto forward = [](pcbdc_point u, pcbdc_point v, pcbdc_point w, pcbdc_point z) {
              return (v.x - u.x) * (z.x - w.x) + (v.y - u.y) * (z.y - w.y) >= 0;
            };
            if (i && !forward(pts[i - 1], pts[i], r[0], r[1])) continue;
            if (j + 2 <= k - 0 && j + 2 < pts.size() &&
                !forward(r[r.size() - 2], r.back(), pts[j + 1], pts[j + 2]))
              continue;
            bool clear = true;
            for (size_t q = 1; clear && q < r.size(); ++q)
              clear = e.clear(r[q - 1], r[q], proto.layers, proto.width_nm, proto.net);
            if (!clear) continue;
            for (size_t q = i; q <= j; ++q) kill(trk[q]);
            for (size_t q = 1; q < r.size(); ++q)
              put({r[q - 1].x, r[q - 1].y, r[q].x, r[q].y, proto.width_nm, 0, proto.net, proto.layers});
            straightened += uint32_t(j - i + 1 - (r.size() - 1));
            ++runs;
            done = true;
            i = j + 1;
            break;
          }
        }
        if (!done) ++i;
      }
    }
    // ---- Step 1b: pairs ----
    // Option PAIRS = "netA|netB|width_nm|gap_nm;...". Net A was routed alone as one fat
    // trace of width 2w+g with net B held back (option PAIR_DEFER). The longest unbranched fat run on
    // one layer is replaced by two tracks of width w, offset +-(w+g)/2 from its centreline: one stays
    // net A and is jogged back to the run's two end points, the other becomes net B and is left for
    // the router to join to B's pads. Both lie inside the fat trace's envelope; every new piece is
    // still checked exactly, and a run that fails is restored whole.
    if (const char *spec = pcbdc::option("PAIRS")) {
      std::string text = spec;
      size_t from = 0;
      while (from < text.size()) {
        const auto stop = text.find(';', from);
        const auto item = text.substr(from, stop == std::string::npos ? std::string::npos : stop - from);
        from = stop == std::string::npos ? text.size() : stop + 1;
        std::vector<std::string> field;
        for (size_t a = 0; a <= item.size();) {
          const auto b = item.find('|', a);
          field.push_back(item.substr(a, b == std::string::npos ? std::string::npos : b - a));
          if (b == std::string::npos) break;
          a = b + 1;
        }
        if (field.size() != 4) continue;
        int32_t na = -1, nb = -1;
        for (uint32_t n = 0; n < d->nets()->size(); ++n) {
          if (d->nets()->Get(n)->name()->str() == field[0]) na = int32_t(n);
          if (d->nets()->Get(n)->name()->str() == field[1]) nb = int32_t(n);
        }
        const int64_t w = std::atoll(field[2].c_str()), g = std::atoll(field[3].c_str());
        if (na < 0 || nb < 0 || w <= 0 || g <= 0) continue;
        pair_net[uint32_t(na)] = pair_net[uint32_t(nb)] = 1;
        if (pair_split_off) continue;
        const int64_t fat = 2 * w + g;
        // Fat segments of A and how many A objects meet at each point (any width, vias included).
        std::map<std::tuple<int64_t, int64_t>, int> degree;
        std::map<std::tuple<uint32_t, int64_t, int64_t>, std::vector<uint32_t>> fat_at;
        const auto total_now = uint32_t(all.size());
        for (uint32_t i = 0; i < total_now; ++i) {
          const auto &m = all[i];
          if (dead[i] || m.net != na) continue;
          ++degree[{m.x1, m.y1}];
          if (m.x1 != m.x2 || m.y1 != m.y2) ++degree[{m.x2, m.y2}];
          if (!m.drill_nm && movable(i) && m.width_nm * 10 >= fat * 9) {
            fat_at[{m.layers, m.x1, m.y1}].push_back(i);
            fat_at[{m.layers, m.x2, m.y2}].push_back(i);
          }
        }
        std::vector<uint8_t> seen(total_now, 0);
        std::vector<uint32_t> best_chain;
        std::vector<pcbdc_point> best_points;
        double best_length = 0;
        for (const auto &[key, list] : fat_at)
          for (auto first : list) {
            if (seen[first]) continue;
            // Walk both ways from this segment through points where exactly two fat segments meet and nothing else.
            std::deque<uint32_t> chain{first};
            std::deque<pcbdc_point> points{{all[first].x1, all[first].y1}, {all[first].x2, all[first].y2}};
            seen[first] = 1;
            for (int side = 0; side < 2; ++side)
              for (;;) {
                const auto tip = side ? points.back() : points.front();
                const auto here = side ? chain.back() : chain.front();
                auto it = fat_at.find({all[here].layers, tip.x, tip.y});
                if (it == fat_at.end() || it->second.size() != 2 || degree[{tip.x, tip.y}] != 2) break;
                const auto other = it->second[0] == here ? it->second[1] : it->second[0];
                if (other == here || seen[other]) break;
                seen[other] = 1;
                const auto &o = all[other];
                const pcbdc_point next_tip = o.x1 == tip.x && o.y1 == tip.y ? pcbdc_point{o.x2, o.y2} : pcbdc_point{o.x1, o.y1};
                if (side) chain.push_back(other), points.push_back(next_tip);
                else chain.push_front(other), points.push_front(next_tip);
              }
            double sum = 0;
            for (size_t k = 1; k < points.size(); ++k) sum += length(points[k - 1], points[k]);
            if (sum > best_length) {
              best_length = sum;
              best_chain.assign(chain.begin(), chain.end());
              best_points.assign(points.begin(), points.end());
            }
          }
        if (pcbdc::option("PAIR_TRACE")) {
          size_t fat_count = 0;
          double fat_mm = 0;
          for (uint32_t i = 0; i < total_now; ++i)
            if (!dead[i] && all[i].net == na && !all[i].drill_nm && all[i].width_nm * 10 >= fat * 9)
              ++fat_count, fat_mm += length({all[i].x1, all[i].y1}, {all[i].x2, all[i].y2}) / 1e6;
          std::fprintf(stderr, "pair-trace %s: fat segments %zu (%.1f mm), movable ends %zu, longest run %.2f mm in %zu pieces\n", field[0].c_str(),
                       fat_count, fat_mm, fat_at.size(), best_length / 1e6, best_chain.size());
        }
        if (best_length < 3'000'000) { ++pairs_refused; continue; }
        const auto layers = all[best_chain.front()].layers;
        // Offset so both tracks stay 1 um inside the run's own envelope; the run must be at least
        // 2w + g + 3 um wide for the gap between them to hold.
        int64_t run_width = all[best_chain.front()].width_nm;
        for (auto i : best_chain) run_width = std::min(run_width, all[i].width_nm);
        const double off = double(run_width - w) / 2 - 1000;
        if (2 * off - double(w) < double(g) + 1000) { ++pairs_refused; continue; }
        // Offset polylines with mitred corners; refuse turns sharper than 90 degrees.
        const auto &P = best_points;
        auto offset_line = [&](double sign, std::vector<pcbdc_point> &out) {
          const size_t n = P.size();
          std::vector<std::pair<double, double>> normal(n - 1);
          for (size_t k = 0; k + 1 < n; ++k) {
            const double dx = double(P[k + 1].x - P[k].x), dy = double(P[k + 1].y - P[k].y), len = std::hypot(dx, dy);
            normal[k] = {-dy / len * sign * off, dx / len * sign * off};
          }
          out.clear();
          out.push_back({P[0].x + std::llround(normal[0].first), P[0].y + std::llround(normal[0].second)});
          for (size_t k = 1; k + 1 < n; ++k) {
            const double ax = double(P[k].x - P[k - 1].x), ay = double(P[k].y - P[k - 1].y), bx = double(P[k + 1].x - P[k].x), by = double(P[k + 1].y - P[k].y);
            const double cross = ax * by - ay * bx, dot = ax * bx + ay * by;
            if (dot < 0) return false;
            if (std::abs(cross) < 1e-6 * std::hypot(ax, ay) * std::hypot(bx, by)) {
              out.push_back({P[k].x + std::llround(normal[k].first), P[k].y + std::llround(normal[k].second)});
              continue;
            }
            if (cross * sign < 0) {
              // Outer side of the turn: bevel, which stays inside the fat trace's rounded corner (a mitre does not).
              out.push_back({P[k].x + std::llround(normal[k - 1].first), P[k].y + std::llround(normal[k - 1].second)});
              out.push_back({P[k].x + std::llround(normal[k].first), P[k].y + std::llround(normal[k].second)});
              continue;
            }
            // Inner side: intersection of the two offset lines.
            const double px = double(P[k].x) + normal[k - 1].first, py = double(P[k].y) + normal[k - 1].second;
            const double qx = double(P[k].x) + normal[k].first, qy = double(P[k].y) + normal[k].second;
            const double t = ((qx - px) * by - (qy - py) * bx) / cross;
            out.push_back({std::llround(px + t * ax), std::llround(py + t * ay)});
          }
          out.push_back({P[n - 1].x + std::llround(normal[n - 2].first), P[n - 1].y + std::llround(normal[n - 2].second)});
          return true;
        };
        std::vector<pcbdc_point> left, right;
        if (!offset_line(1, left) || !offset_line(-1, right)) { ++pairs_refused; continue; }
        // Net B takes the side whose two ends lie nearer B's pads.
        auto reach = [&](const std::vector<pcbdc_point> &line) {
          double sum = 0;
          for (auto tip : {line.front(), line.back()}) {
            double nearest = 1e18;
            for (auto j = candidate.db->net_offsets[uint32_t(nb)]; j < candidate.db->net_offsets[uint32_t(nb) + 1]; ++j)
              nearest = std::min(nearest, length(tip, candidate.pad(candidate.db->net_pads[j])));
            sum += nearest;
          }
          return sum;
        };
        // option PAIR_SIDE=1 takes the other side: the Python flow lays a pair both ways on forks and keeps the better
        // one (the nearer side at the port can be the crossed side at a row of module pins).
        const char *side = pcbdc::option("PAIR_SIDE");
        const bool b_left = (reach(left) <= reach(right)) != (side && *side == '1');
        const auto &line_a = b_left ? right : left;
        // B stops short of each end: beyond the run, net A continues on the centreline (or branches,
        // or drops a via) a track's width from where B's offset line would end. The cut grows until
        // B's pieces are clear (tried below, after A's side is laid).
        const auto full_b = b_left ? left : right;
        auto shortened = [&](double amount) {
          auto line = full_b;
          for (int end = 0; end < 2; ++end) {
            double cut = amount;
            while (line.size() >= 2 && cut > 0) {
              const auto tip = end ? line.back() : line.front();
              const auto inner = end ? line[line.size() - 2] : line[1];
              const double piece = length(tip, inner);
              if (piece <= cut + 1000) {
                cut -= piece;
                if (end) line.pop_back(); else line.erase(line.begin());
                continue;
              }
              const pcbdc_point moved{tip.x + std::llround(double(inner.x - tip.x) * cut / piece), tip.y + std::llround(double(inner.y - tip.y) * cut / piece)};
              (end ? line.back() : line.front()) = moved;
              cut = 0;
            }
          }
          return line;
        };
        const auto mark = uint32_t(all.size());
        for (auto i : best_chain) kill(i);
        bool ok = true;
        auto lay = [&](pcbdc_point u, pcbdc_point v, int32_t net) {
          if (!ok || (u.x == v.x && u.y == v.y)) return;
          const bool tracing = pcbdc::option("PAIR_TRACE") != nullptr;
          const bool explain_before = e.explain_rejection;
          e.explain_rejection = tracing;
          ok = e.clear(u, v, layers, w, net);
          e.explain_rejection = explain_before;
          if (!ok && tracing) {
            std::string what = e.rejection_kind ? e.rejection_kind : "?";
            if (e.rejection_kind && std::string(e.rejection_kind) == "copper" && e.rejection_object < e.state->copper.size()) {
              const auto &o = e.state->copper[e.rejection_object];
              char text[160];
              std::snprintf(text, sizeof text, " %s w=%.3f (%.3f,%.3f)-(%.3f,%.3f)%s", d->nets()->Get(uint32_t(o.net))->name()->c_str(), double(o.width_nm) / 1e6,
                            double(o.x1) / 1e6, double(o.y1) / 1e6, double(o.x2) / 1e6, double(o.y2) / 1e6, o.drill_nm ? " via" : "");
              what += text;
            } else if (e.rejection_kind && std::string(e.rejection_kind) == "pad" && e.rejection_object < d->pads()->size()) {
              const auto pad = d->pads()->Get(e.rejection_object);
              what += " " + d->components()->Get(uint32_t(pad->component()))->reference()->str() + "." + pad->number()->str();
            }
            std::fprintf(stderr, "pair-trace %s: piece (%.3f,%.3f)-(%.3f,%.3f) of net %s blocked by %s\n", field[0].c_str(), double(u.x) / 1e6,
                         double(u.y) / 1e6, double(v.x) / 1e6, double(v.y) / 1e6, d->nets()->Get(uint32_t(net))->name()->c_str(), what.c_str());
          }
          if (ok) put({u.x, u.y, v.x, v.y, w, 0, net, layers});
        };
        lay(P.front(), line_a.front(), na);
        for (size_t k = 1; k < line_a.size(); ++k) lay(line_a[k - 1], line_a[k], na);
        lay(line_a.back(), P.back(), na);
        if (ok) {
          // First cut whose B pieces are all clear; at least half the run must remain coupled.
          bool placed_b = false;
          for (double cut : {600'000.0, 1'000'000.0, 1'500'000.0, 2'200'000.0, 3'000'000.0, 4'000'000.0}) {
            const auto line_b = shortened(cut);
            double kept = 0;
            for (size_t k = 1; k < line_b.size(); ++k) kept += length(line_b[k - 1], line_b[k]);
            if (line_b.size() < 2 || kept < best_length / 2) break;
            bool free = true;
            for (size_t k = 1; k < line_b.size() && free; ++k)
              free = (line_b[k - 1].x == line_b[k].x && line_b[k - 1].y == line_b[k].y) || e.clear(line_b[k - 1], line_b[k], layers, w, nb);
            if (!free) continue;
            for (size_t k = 1; k < line_b.size(); ++k) lay(line_b[k - 1], line_b[k], nb);
            placed_b = true;
            break;
          }
          if (!placed_b) {
            if (pcbdc::option("PAIR_TRACE")) lay(shortened(600'000)[0], shortened(600'000)[1], nb); // reports the blocker
            ok = false;
          }
        }
        if (!ok) {
          for (auto i = mark; i < uint32_t(all.size()); ++i) kill(i);
          for (auto i : best_chain) dead[i] = 0, e.copper_enabled[i] = 1;
          ++pairs_refused;
          continue;
        }
        ++pairs_split;
        pair_mm += best_length / 1e6;
      }
    }
    // ---- Step 1c: length match ----
    // Option PAIR_MATCH_NM: the skew to leave at most. Run after net B is joined: the
    // pair's lengths are the sums of each net's track lengths (as the diff-pair audit measures them). The
    // shorter net gets a trombone on one of its straight tracks: k rectangular bumps of height h <= 1 mm,
    // each s = max(3w, 0.4 mm) wide with s between them, adding 2hk; uncoupled tracks (breakouts) are
    // tried first, the side away from the partner first, the longest track first. Every piece is checked
    // exactly; a track that fails is restored. Repeated (at most six tracks) until the skew is within half
    // the target, or no track takes a bump.
    if (const char *match = pcbdc::option("PAIR_MATCH_NM"); match && *match && pcbdc::option("PAIRS")) {
      const double target = std::max(0.0, std::atof(match));
      const std::string text = pcbdc::option("PAIRS");
      std::map<std::string, int32_t> net_of;
      for (uint32_t n = 0; n < d->nets()->size(); ++n) net_of[d->nets()->Get(n)->name()->str()] = int32_t(n);
      auto net_length = [&](int32_t n) {
        double sum = 0;
        for (uint32_t i = 0; i < all.size(); ++i)
          if (!dead[i] && all[i].net == n && !all[i].drill_nm) sum += length({all[i].x1, all[i].y1}, {all[i].x2, all[i].y2});
        return sum;
      };
      // Distance from p to piece c and the nearest point on it.
      auto nearest = [](pcbdc_point p, int64_t x1, int64_t y1, int64_t x2, int64_t y2, double &qx, double &qy) {
        const double dx = double(x2 - x1), dy = double(y2 - y1), l2 = dx * dx + dy * dy;
        const double t = l2 > 0 ? std::clamp(((double(p.x) - double(x1)) * dx + (double(p.y) - double(y1)) * dy) / l2, 0.0, 1.0) : 0.0;
        qx = double(x1) + t * dx, qy = double(y1) + t * dy;
        return std::hypot(double(p.x) - qx, double(p.y) - qy);
      };
      for (size_t from = 0; from < text.size();) {
        const auto stop = text.find(';', from);
        const auto item = text.substr(from, stop == std::string::npos ? std::string::npos : stop - from);
        from = stop == std::string::npos ? text.size() : stop + 1;
        std::vector<std::string> field;
        for (size_t a = 0; a <= item.size();) {
          const auto b = item.find('|', a);
          field.push_back(item.substr(a, b == std::string::npos ? std::string::npos : b - a));
          if (b == std::string::npos) break;
          a = b + 1;
        }
        if (field.size() != 4 || !net_of.contains(field[0]) || !net_of.contains(field[1])) continue;
        const int32_t na = net_of[field[0]], nb = net_of[field[1]];
        const int64_t g = std::atoll(field[3].c_str());
        for (int round = 0; round < 6; ++round) {
          const double la = net_length(na), lb = net_length(nb), skew = std::abs(la - lb);
          if (skew <= target) break;
          const int32_t mine = la < lb ? na : nb, partner = la < lb ? nb : na;
          const double need = skew - target / 2;
          // Candidates of the shorter net are chains: tracks joined end to end where exactly two pieces of the
          // same layer and width meet and no via or pad sits at the joint. A chain is replaced by the straight
          // track between its ends plus the bumps; a staircase of 0.1-0.3 mm steps as the router lays it
          // has no single piece long enough for a bump. (coupled, -straight length, chain).
          std::map<std::tuple<uint32_t, int64_t, int64_t>, std::vector<uint32_t>> ends;
          std::set<std::pair<int64_t, int64_t>> vias;
          for (uint32_t i = 0; i < all.size(); ++i) {
            if (dead[i] || all[i].net != mine) continue;
            if (all[i].drill_nm) { vias.insert({all[i].x1, all[i].y1}); continue; }
            ends[{all[i].layers, all[i].x1, all[i].y1}].push_back(i);
            ends[{all[i].layers, all[i].x2, all[i].y2}].push_back(i);
          }
          auto at_pad = [&](pcbdc_point p, const pcbdc_copper &m) {
            const pcbdc_copper point{p.x, p.y, p.x, p.y, 0, 0, m.net, m.layers};
            for (auto k = candidate.db->net_offsets[uint32_t(mine)]; k < candidate.db->net_offsets[uint32_t(mine) + 1]; ++k)
              if (copper_pad_contact(candidate, candidate.db->net_pads[k], point)) return true;
            return false;
          };
          // The piece continuing t at p, or none.
          auto onward = [&](uint32_t t, pcbdc_point p) {
            const auto it = ends.find({all[t].layers, p.x, p.y});
            if (it == ends.end() || it->second.size() != 2 || vias.contains({p.x, p.y})) return none;
            const auto o = it->second[0] == t ? it->second[1] : it->second[0];
            if (o == t || !movable(o) || all[o].width_nm != all[t].width_nm || at_pad(p, all[t])) return none;
            return o;
          };
          auto other_end = [&](uint32_t t, pcbdc_point p) {
            return all[t].x1 == p.x && all[t].y1 == p.y ? pcbdc_point{all[t].x2, all[t].y2} : pcbdc_point{all[t].x1, all[t].y1};
          };
          struct Chain { std::vector<uint32_t> pieces; pcbdc_point a, b; double path; };
          std::vector<Chain> chains;
          std::vector<uint8_t> taken(all.size(), 0);
          for (uint32_t i = 0; i < all.size(); ++i) {
            if (taken[i] || all[i].net != mine || !movable(i)) continue;
            Chain c{{i}, {all[i].x1, all[i].y1}, {all[i].x2, all[i].y2}, 0};
            taken[i] = 1;
            for (int direction = 0; direction < 2; ++direction) {
              uint32_t t = i;
              pcbdc_point p = direction ? c.b : c.a;
              for (;;) {
                const auto o = onward(t, p);
                if (o == none || taken[o]) break;
                taken[o] = 1;
                c.pieces.push_back(o);
                p = other_end(o, p);
                t = o;
              }
              (direction ? c.b : c.a) = p;
            }
            for (auto piece : c.pieces) c.path += length({all[piece].x1, all[piece].y1}, {all[piece].x2, all[piece].y2});
            chains.push_back(std::move(c));
          }
          std::vector<std::tuple<int, double, uint32_t>> order;
          for (uint32_t ci = 0; ci < chains.size(); ++ci) {
            const auto &c = chains[ci];
            const pcbdc_copper &m = all[c.pieces[0]];
            const pcbdc_point mid{(c.a.x + c.b.x) / 2, (c.a.y + c.b.y) / 2};
            double best = 1e18, qx, qy;
            for (uint32_t j = 0; j < all.size(); ++j)
              if (!dead[j] && all[j].net == partner && !all[j].drill_nm && (all[j].layers & m.layers))
                best = std::min(best, nearest(mid, all[j].x1, all[j].y1, all[j].x2, all[j].y2, qx, qy) - double(m.width_nm + all[j].width_nm) / 2);
            order.push_back({best <= 1.5 * double(g) ? 1 : 0, -length(c.a, c.b), ci});
          }
          std::sort(order.begin(), order.end());
          bool laid = false;
          for (const auto &[coupled, negative, ci] : order) {
            if (laid) break;
            const auto &chain = chains[ci];
            const pcbdc_copper base{chain.a.x, chain.a.y, chain.b.x, chain.b.y, all[chain.pieces[0]].width_nm, 0, mine, all[chain.pieces[0]].layers};
            const double L = -negative, w = double(base.width_nm), s = std::max(3 * w, 400'000.0), margin = 500'000.0;
            // Straightening the chain gives back its detour; the bumps make that up as well.
            const double need_here = need + (chain.path - L);
            const double usable = L - 2 * margin;
            const int kmax = int(std::floor((usable + s) / (2 * s)));
            if (kmax < 1) continue;
            // Sizes to try: the bumps the need asks for, then fewer and lower ones, since a smaller trombone fits
            // where the full one does not.
            const int k_need = std::min(kmax, std::max(1, int(std::ceil(need_here / 2'000'000.0))));
            std::vector<std::pair<int, double>> sizes;
            for (int kk = k_need; kk >= 1; --kk)
              for (const double cap : {1'000'000.0, 600'000.0, 350'000.0}) {
                const double hh = std::clamp(need_here / (2.0 * kk), 100'000.0, cap);
                if (sizes.empty() || sizes.back() != std::pair<int, double>{kk, hh}) sizes.push_back({kk, hh});
              }
            for (const auto &size_try : sizes) {
              if (laid) break;
              const int k = size_try.first;
              const double h = size_try.second;
              if (2 * h * k <= chain.path - L) continue;   // would not lengthen the net
              const double span = (2 * k - 1) * s, a0 = margin + (usable - span) / 2;
              const double ux = double(base.x2 - base.x1) / L, uy = double(base.y2 - base.y1) / L;
              // Nothing else of the net may join the track where the bumps go (a T or a pad would be cut off).
              bool joined = false;
              auto inside = [&](pcbdc_point p, double reach) {
                const double t = (double(p.x - base.x1) * ux + double(p.y - base.y1) * uy);
                const double off = std::abs(-double(p.x - base.x1) * uy + double(p.y - base.y1) * ux);
                return t > a0 - s && t < a0 + span + s && off < reach;
              };
              for (uint32_t j = 0; j < all.size() && !joined; ++j)
                if (std::find(chain.pieces.begin(), chain.pieces.end(), j) == chain.pieces.end() && !dead[j] && all[j].net == mine)
                  joined = inside({all[j].x1, all[j].y1}, w + double(all[j].width_nm)) || inside({all[j].x2, all[j].y2}, w + double(all[j].width_nm));
              for (auto j = candidate.db->net_offsets[uint32_t(mine)]; j < candidate.db->net_offsets[uint32_t(mine) + 1] && !joined; ++j) {
                const auto size = d->pads()->Get(candidate.db->net_pads[j])->size();
                joined = inside(candidate.pad(candidate.db->net_pads[j]), w + h + (size ? std::hypot(double(size->x()), double(size->y())) / 2 : 0));
              }
              if (joined) continue;
              // Everything of the net the chain touches (copper and pads) must still touch the new path: a
              // branch or pad met mid-chain would be cut off by the straightening and roll back the whole polish.
              std::vector<uint32_t> touched_copper, touched_pads;
              for (uint32_t j = 0; j < all.size(); ++j)
                if (!dead[j] && all[j].net == mine && std::find(chain.pieces.begin(), chain.pieces.end(), j) == chain.pieces.end())
                  for (auto piece : chain.pieces)
                    if (copper_contact(all[piece], all[j])) { touched_copper.push_back(j); break; }
              for (auto j = candidate.db->net_offsets[uint32_t(mine)]; j < candidate.db->net_offsets[uint32_t(mine) + 1]; ++j)
                for (auto piece : chain.pieces)
                  if (copper_pad_contact(candidate, candidate.db->net_pads[j], all[piece])) { touched_pads.push_back(candidate.db->net_pads[j]); break; }
              // Away from the partner first.
              double sideways = 0, qx, qy, best = 1e18;
              const pcbdc_point mid{(base.x1 + base.x2) / 2, (base.y1 + base.y2) / 2};
              for (uint32_t j = 0; j < all.size(); ++j)
                if (!dead[j] && all[j].net == partner && !all[j].drill_nm && (all[j].layers & base.layers)) {
                  const double dist = nearest(mid, all[j].x1, all[j].y1, all[j].x2, all[j].y2, qx, qy);
                  if (dist < best) best = dist, sideways = -uy * (qx - double(mid.x)) + ux * (qy - double(mid.y));
                }
              for (const double side : {sideways > 0 ? -1.0 : 1.0, sideways > 0 ? 1.0 : -1.0}) {
                const double nx = -uy * side * h, ny = ux * side * h;
                std::vector<pcbdc_point> path{{base.x1, base.y1}};
                for (int b = 0; b < k; ++b) {
                  const double t0 = a0 + 2 * b * s, t1 = t0 + s;
                  const double x0 = double(base.x1) + ux * t0, y0 = double(base.y1) + uy * t0, x1 = double(base.x1) + ux * t1, y1 = double(base.y1) + uy * t1;
                  path.push_back({std::llround(x0), std::llround(y0)});
                  path.push_back({std::llround(x0 + nx), std::llround(y0 + ny)});
                  path.push_back({std::llround(x1 + nx), std::llround(y1 + ny)});
                  path.push_back({std::llround(x1), std::llround(y1)});
                }
                path.push_back({base.x2, base.y2});
                for (auto piece : chain.pieces) kill(piece);
                const auto mark = uint32_t(all.size());
                bool ok = true;
                for (size_t q = 1; q < path.size() && ok; ++q) {
                  if (path[q - 1].x == path[q].x && path[q - 1].y == path[q].y) continue;
                  ok = e.clear(path[q - 1], path[q], base.layers, base.width_nm, mine);
                  if (ok) put({path[q - 1].x, path[q - 1].y, path[q].x, path[q].y, base.width_nm, 0, mine, base.layers});
                }
                for (auto j : touched_copper) {
                  if (!ok) break;
                  bool hit = false;
                  for (auto q = mark; q < uint32_t(all.size()) && !hit; ++q) hit = copper_contact(all[q], all[j]);
                  ok = hit;
                }
                for (auto pad : touched_pads) {
                  if (!ok) break;
                  bool hit = false;
                  for (auto q = mark; q < uint32_t(all.size()) && !hit; ++q) hit = copper_pad_contact(candidate, pad, all[q]);
                  ok = hit;
                }
                if (ok) {
                  laid = true;
                  ++pairs_matched;
                  pair_match_mm += (2 * h * k - (chain.path - L)) / 1e6;
                  break;
                }
                for (auto j = mark; j < uint32_t(all.size()); ++j) kill(j);
                for (auto piece : chain.pieces) dead[piece] = 0, e.copper_enabled[piece] = 1;
              }
            }
          }
          if (!laid) { ++pair_match_refused; break; }
        }
      }
    }
    if (pair_only) throw Stop();
    // ---- Step 2r: rails (option POLISH_RAILS) ----
    // Replaces step 2 for the octilinear tracks of rail nets (preferred width above the net's width; pair
    // nets excluded), in three named steps: shift_runs (2r-A) moves a straight run sideways where that lets
    // it keep the preferred width, widen_runs (2r-B) gives each obstacle along a run one neck of one width,
    // and after step 2, tidy (2r-C) straightens again, slides runs onto the line of a parallel run they jog
    // to, and removes pieces under 0.3 mm. Every change goes through swap_rails: the new pieces must be
    // clear, and everything the old pieces touched (copper and pads of the net) must stay joined through the
    // new ones. The audit at the end stays the gate.
    for (uint32_t n = 0; polish_rails && n < d->nets()->size(); ++n) {
      const auto net = d->nets()->Get(n);
      rail_net[n] = !pair_net[n] && net->preferred_width_nm() > net->width_nm();
    }
    // ---- Step 2r: rail index (joints, neighbours) ----
    // rj: the movable rail tracks ending at each (net, layers, point); lay and retire keep it current.
    // near_copper and near_pads find what of the same net touches a piece through the copper grid and the pad
    // index, so a change costs what is around it, not what is on the net (power nets can have hundreds of pieces).
    using Joint = std::tuple<int32_t, uint32_t, int64_t, int64_t>;
    std::map<Joint, std::vector<uint32_t>> rj;
    auto rail_track = [&](uint32_t i) { return !all[i].drill_nm && rail_net[uint32_t(all[i].net)] && movable(i); };
    auto index_rails = [&] {
      rj.clear();
      for (uint32_t i = 0; i < all.size(); ++i) {
        if (!rail_track(i)) continue;
        rj[{all[i].net, all[i].layers, all[i].x1, all[i].y1}].push_back(i);
        rj[{all[i].net, all[i].layers, all[i].x2, all[i].y2}].push_back(i);
      }
    };
    auto lay = [&](const pcbdc_copper &m) {
      put(m);
      const auto id = uint32_t(all.size() - 1);
      if (!rail_track(id)) return;
      rj[{m.net, m.layers, m.x1, m.y1}].push_back(id);
      rj[{m.net, m.layers, m.x2, m.y2}].push_back(id);
    };
    auto retire = [&](uint32_t i) {
      const auto m = all[i];
      for (auto key : {Joint{m.net, m.layers, m.x1, m.y1}, Joint{m.net, m.layers, m.x2, m.y2}})
        if (auto it = rj.find(key); it != rj.end()) {
          std::erase(it->second, i);
          if (it->second.empty()) rj.erase(it);
        }
      kill(i);
    };
    std::vector<uint32_t> stamp, pad_buffer(np);
    uint32_t stamp_now = 0;
    // Live copper of m's net that touches m (m itself excluded when it is in the list), in index order.
    auto near_copper = [&](const pcbdc_copper &m) {
      std::vector<uint32_t> found;
      if (stamp.size() < all.size()) stamp.resize(all.size() + 1024, 0);
      if (++stamp_now == 0) std::fill(stamp.begin(), stamp.end(), 0), stamp_now = 1;
      const auto h = m.width_nm / 2 + 2;
      const Bounds area{std::min(m.x1, m.x2) - h, std::min(m.y1, m.y2) - h, std::max(m.x1, m.x2) + h, std::max(m.y1, m.y2) + h};
      const auto &grid = e.state->index;
      grid.cells(area, m.layers, [&](size_t cell) {
        const auto &page = grid.pages[cell / 64];
        if (!page || !page->cells[cell % 64]) return;
        for (auto i : *page->cells[cell % 64])
          if (i < all.size() && stamp[i] != stamp_now) {
            stamp[i] = stamp_now;
            if (!dead[i] && all[i].net == m.net && copper_contact(m, all[i])) found.push_back(i);
          }
      });
      std::sort(found.begin(), found.end());
      return found;
    };
    // Pads of m's net that m touches.
    auto near_pads = [&](const pcbdc_copper &m) {
      std::vector<uint32_t> found;
      const auto h = m.width_nm / 2 + 2;
      const Bounds area{std::min(m.x1, m.x2) - h, std::min(m.y1, m.y2) - h, std::max(m.x1, m.x2) + h, std::max(m.y1, m.y2) + h};
      const auto count = candidate.query(area, m.layers, pad_buffer.data());
      for (size_t k = 0; k < count; ++k)
        if (d->pads()->Get(pad_buffer[k])->net() == m.net && copper_pad_contact(candidate, pad_buffer[k], m)) found.push_back(pad_buffer[k]);
      std::sort(found.begin(), found.end());
      found.erase(std::unique(found.begin(), found.end()), found.end());
      return found;
    };
    auto ends_at = [&](int32_t net, uint32_t layers, pcbdc_point p) {
      const auto it = rj.find({net, layers, p.x, p.y});
      return it == rj.end() ? std::vector<uint32_t>{} : it->second;
    };
    auto same = [](pcbdc_point a, pcbdc_point b) { return a.x == b.x && a.y == b.y; };
    auto heading = [](pcbdc_point a, pcbdc_point b) {
      return pcbdc_point{int64_t(b.x > a.x) - int64_t(b.x < a.x), int64_t(b.y > a.y) - int64_t(b.y < a.y)};
    };
    // A pad, via or copper that may not move (protected, plane) of the net at p: such a point is not a plain
    // joint and stays where it is. Other rail tracks merely overlapping p do not count (short staircase steps
    // overlap their second neighbours); swap_rails keeps whatever they touch joined.
    // With `pads` false only vias and fixed copper count: a run may pass over a pad of its own net and still
    // move, since swap_rails requires that pad to stay touched.
    auto blocked_at = [&](int32_t net, uint32_t layers, pcbdc_point p, bool pads = true) {
      const pcbdc_copper dot{p.x, p.y, p.x, p.y, 0, 0, net, layers};
      if (pads && !near_pads(dot).empty()) return true;
      for (auto id : near_copper(dot))
        if (!rail_track(id)) return true;
      return false;
    };
    // ---- Step 2r-E: light branches (option RAIL_LIGHT_PADS) ----
    // RAIL_LIGHT_PADS = design pad indices, comma separated: pads whose connection the planner lays at the net's
    // minimum width (a pull-up, an LED's resistor). The copper that serves only such a pad, from the pad to the
    // first point where anything else of the net joins (a junction, another pad, a via, fixed copper or a track
    // overlapping the joint), is light: never widened, shifted for width or counted as a neck. It is still
    // tidied. mark_light recomputes the marks (tidying replaces pieces) before each shift and widen.
    std::vector<uint32_t> light_pads;
    if (const char *v = pcbdc::option("RAIL_LIGHT_PADS"); v && polish_rails)
      for (const char *c = v; *c;) {
        char *stop = nullptr;
        const auto pad = std::strtoul(c, &stop, 10);
        if (stop == c) { ++c; continue; }
        if (pad < np) light_pads.push_back(uint32_t(pad));
        c = stop;
      }
    std::vector<uint8_t> light;
    auto is_light = [&](uint32_t i) { return i < light.size() && light[i]; };
    auto mark_light = [&] {
      light.assign(all.size(), 0);
      light_mm = 0;
      for (auto pad : light_pads) {
        const auto net = d->pads()->Get(pad)->net();
        if (net < 0 || !rail_net[uint32_t(net)]) continue;
        const auto centre = candidate.pad(pad);
        const auto size = d->pads()->Get(pad)->size();
        const int64_t reach = (size ? int64_t(std::hypot(double(size->x()), double(size->y())) / 2) : 0) + 2;
        std::vector<uint32_t> todo;
        // Start at a track that ends at the pad with nothing else ending there: the pad is the branch's leaf.
        // A trunk that merely passes over the pad has no such end, and nothing is light.
        for (auto i : near_copper({centre.x - reach, centre.y, centre.x + reach, centre.y, 2 * reach, 0, net, uint32_t(-1)})) {
          if (!rail_track(i) || !copper_pad_contact(candidate, pad, all[i])) continue;
          for (auto p : {pcbdc_point{all[i].x1, all[i].y1}, pcbdc_point{all[i].x2, all[i].y2}}) {
            const pcbdc_copper dot{p.x, p.y, p.x, p.y, 0, 0, net, all[i].layers};
            if (copper_pad_contact(candidate, pad, dot) && ends_at(net, all[i].layers, p).size() == 1) todo.push_back(i);
          }
        }
        if (todo.size() != 1) todo.clear();   // more than one leaf end in the pad: not a single branch
        while (!todo.empty()) {
          const auto t = todo.back();
          todo.pop_back();
          if (light[t]) continue;
          light[t] = 1;
          light_mm += length({all[t].x1, all[t].y1}, {all[t].x2, all[t].y2}) / 1e6;
          for (auto p : {pcbdc_point{all[t].x1, all[t].y1}, pcbdc_point{all[t].x2, all[t].y2}}) {
            const pcbdc_copper dot{p.x, p.y, p.x, p.y, 0, 0, net, all[t].layers};
            if (copper_pad_contact(candidate, pad, dot)) continue;   // the pad's own end
            auto list = ends_at(net, all[t].layers, p);
            std::erase(list, t);
            if (list.size() != 1 || blocked_at(net, all[t].layers, p)) continue;
            bool plain = true;
            for (auto i : near_copper(dot)) plain &= i == t || i == list[0];
            if (plain) todo.push_back(list[0]);
          }
        }
      }
    };
    // ---- Step 2r: swap_rails (the one way rails steps change copper) ----
    // Replaces pieces `gone` by `fresh` when every fresh piece is clear and the objects that touched the gone
    // pieces (copper and pads of the net) are still one connected group through the fresh pieces and their
    // own contacts, the fresh pieces included. A local, sufficient test: it never relies on the rest of the board,
    // and it looks only at the neighbourhood of the gone pieces (near_copper, near_pads).
    auto swap_rails = [&](const std::vector<uint32_t> &gone, std::vector<pcbdc_copper> fresh) {
      std::erase_if(fresh, [](const pcbdc_copper &m) { return m.x1 == m.x2 && m.y1 == m.y2; });
      if (gone.empty()) return false;
      const auto net = all[gone[0]].net;
      for (auto k : gone) e.copper_enabled[k] = 0;
      bool ok = true;
      try {
        for (size_t q = 0; ok && q < fresh.size(); ++q)
          ok = e.clear({fresh[q].x1, fresh[q].y1}, {fresh[q].x2, fresh[q].y2}, fresh[q].layers, fresh[q].width_nm, net);
      } catch (const Stop &) {
        for (auto k : gone) e.copper_enabled[k] = 1;
        throw;
      }
      for (auto k : gone) e.copper_enabled[k] = 1;
      if (!ok) return false;
      std::vector<uint32_t> touched, pads;   // what the gone pieces touch, found locally
      for (auto k : gone) {
        for (auto id : near_copper(all[k])) touched.push_back(id);
        for (auto pad : near_pads(all[k])) pads.push_back(pad);
      }
      std::sort(touched.begin(), touched.end());
      touched.erase(std::unique(touched.begin(), touched.end()), touched.end());
      std::erase_if(touched, [&](uint32_t id) { return std::find(gone.begin(), gone.end(), id) != gone.end(); });
      std::sort(pads.begin(), pads.end());
      pads.erase(std::unique(pads.begin(), pads.end()), pads.end());
      std::vector<pcbdc_copper> metal;   // touched copper, then the fresh pieces
      for (auto id : touched) metal.push_back(all[id]);
      metal.insert(metal.end(), fresh.begin(), fresh.end());
      const size_t nm = metal.size(), total = nm + pads.size();
      if (!total) return false;
      std::vector<size_t> root(total);
      std::iota(root.begin(), root.end(), size_t(0));
      std::function<size_t(size_t)> find = [&](size_t x) { return root[x] == x ? x : root[x] = find(root[x]); };
      for (size_t a = 0; a < nm; ++a) {
        for (size_t b = a + 1; b < nm; ++b)
          if (copper_contact(metal[a], metal[b])) root[find(a)] = find(b);
        for (size_t p = 0; p < pads.size(); ++p)
          if (copper_pad_contact(candidate, pads[p], metal[a])) root[find(a)] = find(nm + p);
      }
      for (size_t x = 1; x < total; ++x)
        if (find(x) != find(0)) return false;
      for (auto k : gone) retire(k);
      for (const auto &m : fresh) lay(m);
      return true;
    };
    // ---- Step 2r: runs and slides ----
    // A run: a maximal chain of collinear rail tracks of one net and layer through plain joints (exactly two
    // tracks end there and no via or fixed copper of the net is at the point). mode 0: collinear (a run; it may
    // pass over pads of its net); mode 1: equal widths in any direction, stopping at pads too (for
    // straightening); mode 2: octilinear pieces of any width in any direction, through pads and vias as well
    // (a path, for widening, which moves no centreline).
    struct Run { std::vector<uint32_t> trk; std::vector<pcbdc_point> pts; pcbdc_point u; int32_t net; uint32_t layers; };
    auto walk = [&](uint32_t t, int mode) {
      Run r{{t}, {{all[t].x1, all[t].y1}, {all[t].x2, all[t].y2}}, {}, all[t].net, all[t].layers};
      r.u = heading(r.pts[0], r.pts[1]);
      for (int side = 0; side < 2; ++side)
        for (size_t guard = 0; guard < all.size(); ++guard) {
          const auto tip = side ? r.pts.back() : r.pts.front();
          const auto here = side ? r.trk.back() : r.trk.front();
          const auto list = ends_at(r.net, r.layers, tip);
          if (list.size() != 2 || (mode != 2 && blocked_at(r.net, r.layers, tip, mode == 1))) break;
          const auto o = list[0] == here ? list[1] : list[0];
          if (std::find(r.trk.begin(), r.trk.end(), o) != r.trk.end() || (mode == 2 && is_light(o))) break;
          const auto q = far(o, tip);
          if (mode == 0) {
            const auto h = heading(tip, q);
            if (!octilinear(tip, q) || h.x != (side ? r.u.x : -r.u.x) || h.y != (side ? r.u.y : -r.u.y)) break;
          } else if (mode == 1 ? all[o].width_nm != all[t].width_nm : !octilinear(tip, q))
            break;
          if (side) r.trk.push_back(o), r.pts.push_back(q);
          else r.trk.insert(r.trk.begin(), o), r.pts.insert(r.pts.begin(), q);
        }
      return r;
    };
    // slide: the pieces that move a horizontal or vertical run by s along its normal n. At each end the
    // other tracks adapt: one track at 45 degrees keeps its line and the joint moves along it; otherwise
    // every other track must be perpendicular to the run (a bend, or the bar of a T whose stem is the run)
    // and simply gets longer or shorter. A track that shrinks to nothing is dropped; one that would turn
    // over, an end with no other track (a pad entry), and an end at a via or fixed copper refuse the slide.
    // An end passing over a pad of the net may move: swap_rails requires the pad to stay touched.
    struct Slide { std::vector<uint32_t> gone; std::vector<pcbdc_copper> fresh; pcbdc_point a, b; };
    // `loose` (for tidy_joints): tracks at one end that the caller removes itself; that end then moves straight
    // along n and needs no other track, but every remaining one there must be perpendicular.
    // `open` (bit 0 front, bit 1 back; for shift_stretch): that end is a cut inside a run; it moves straight along
    // n and the caller joins it to the unmoved part.
    auto slide = [&](const Run &r, int64_t s, Slide &out, const std::vector<uint32_t> &loose = {}, int open = 0) {
      if (r.u.x && r.u.y) return false;
      const pcbdc_point n{-r.u.y, r.u.x};
      out = Slide{r.trk, {}, {}, {}};
      pcbdc_point moved[2];
      for (int end = 0; end < 2; ++end) {
        const auto J = end ? r.pts.back() : r.pts.front();
        if ((open >> end) & 1) {
          moved[end] = {J.x + s * n.x, J.y + s * n.y};
          continue;
        }
        if (blocked_at(r.net, r.layers, J, false)) return false;
        auto others = ends_at(r.net, r.layers, J);
        std::erase(others, end ? r.trk.back() : r.trk.front());
        const auto before = others.size();
        for (auto o : loose) std::erase(others, o);
        const bool freed = others.size() != before;
        if (others.empty() && !freed) return false;
        pcbdc_point to{J.x + s * n.x, J.y + s * n.y};
        if (others.size() == 1 && !freed) {
          const auto q = far(others[0], J);
          const auto v = heading(J, q);
          const auto a = v.x * r.u.x + v.y * r.u.y, b = v.x * n.x + v.y * n.y;
          if (!octilinear(J, q) || !b) return false;
          to = {to.x + s * a * b * r.u.x, to.y + s * a * b * r.u.y};
        }
        for (auto o : others) {
          const auto q = far(o, J);
          const auto v = heading(J, q);
          if (!octilinear(J, q) || ((others.size() > 1 || freed) && v.x * r.u.x + v.y * r.u.y)) return false;
          if (std::find(out.gone.begin(), out.gone.end(), o) != out.gone.end()) return false;
          out.gone.push_back(o);
          if (same(q, to)) continue;
          const auto w = heading(to, q);
          if (w.x != v.x || w.y != v.y || !octilinear(to, q)) return false;
          out.fresh.push_back({to.x, to.y, q.x, q.y, all[o].width_nm, 0, r.net, r.layers});
        }
        moved[end] = to;
      }
      auto p = r.pts;
      for (auto &q : p) q = {q.x + s * n.x, q.y + s * n.y};
      p.front() = moved[0];
      p.back() = moved[1];
      for (size_t q = 0; q + 1 < p.size(); ++q) {
        if (same(p[q], p[q + 1])) continue;   // an end piece the moved joint swallowed
        const auto h = heading(p[q], p[q + 1]);
        if (h.x != r.u.x || h.y != r.u.y) return false;
        out.fresh.push_back({p[q].x, p[q].y, p[q + 1].x, p[q + 1].y, all[r.trk[q]].width_nm, 0, r.net, r.layers});
      }
      out.a = moved[0];
      out.b = moved[1];
      return true;
    };
    // Length of a..b that is not clear at width w, found by bisecting to 0.2 mm.
    std::function<double(pcbdc_point, pcbdc_point, uint32_t, int64_t, int32_t)> blocked_length =
        [&](pcbdc_point a, pcbdc_point b, uint32_t layers, int64_t w, int32_t net) -> double {
      if (e.clear(a, b, layers, w, net)) return 0;
      if (length(a, b) < 400'000 || !octilinear(a, b)) return length(a, b);
      const pcbdc_point mid{a.x + (b.x - a.x) / 2, a.y + (b.y - a.y) / 2};
      return blocked_length(a, mid, layers, w, net) + blocked_length(mid, b, layers, w, net);
    };
    auto preferred_of = [&](int32_t net) { return d->nets()->Get(uint32_t(net))->preferred_width_nm(); };
    // ---- Step 2r-F: shift_stretch ----
    // An obstacle on one side of a run should not narrow it on both: the blocked stretch moves over instead
    // and keeps the full width. Along a horizontal or vertical run, the parts not clear at the preferred width
    // (bisected to 0.1-0.2 mm, parts less than twice the preferred width apart joined) form stretches; the
    // longest first, a stretch of 0.5 mm or more moves by the smallest offset (0.05 to 0.5 mm, nearest first,
    // both sides) at which it is clear at the preferred width, together with a margin of 0 to 0.6 mm on each
    // side that its joins need. Each end of the moved stretch joins the unmoved run by one 45 degree piece
    // (offset x 1.41 long, so under 0.3 mm for offsets under 0.21 mm: such a join lies inside the copper of the
    // two pieces it joins, and it is kept although it is short); a stretch within 0.3 mm of a run end moves
    // that end instead, by slide's rules, or, where that end is a junction slide cannot move, keeps it and
    // joins it by a perpendicular piece |s| long. When no offset clears the preferred width (obstacles on both sides),
    // the offset giving the widest ladder width for the moved stretch and its joins is taken (the track centred
    // in the gap), if that is wider than what the stretch gets where it is. One stretch per run per call.
    auto shift_stretch = [&](const Run &r) {
      if (r.u.x && r.u.y) return false;
      const auto preferred = preferred_of(r.net);
      const int64_t lo = std::max<int64_t>(1, d->nets()->Get(uint32_t(r.net))->width_nm());
      const pcbdc_point p0 = r.pts.front();
      const size_t k = r.trk.size();
      std::vector<int64_t> at_t(k + 1);
      for (size_t q = 0; q <= k; ++q) at_t[q] = (r.pts[q].x - p0.x) * r.u.x + (r.pts[q].y - p0.y) * r.u.y;
      const int64_t L = at_t[k];
      auto point = [&](int64_t t) { return pcbdc_point{p0.x + t * r.u.x, p0.y + t * r.u.y}; };
      auto width_at = [&](int64_t t) {
        size_t q = 0;
        while (q + 1 < k && at_t[q + 1] <= t) ++q;
        return all[r.trk[q]].width_nm;
      };
      std::vector<std::pair<int64_t, int64_t>> blocked;
      std::function<void(int64_t, int64_t)> scan = [&](int64_t a, int64_t b) {
        if (e.clear(point(a), point(b), r.layers, preferred, r.net)) return;
        if (b - a >= 200'000) {
          const auto m = a + (b - a) / 2;
          scan(a, m);
          return scan(m, b);
        }
        if (!blocked.empty() && blocked.back().second + 2 * preferred > a) blocked.back().second = b;
        else blocked.push_back({a, b});
      };
      scan(0, L);
      std::stable_sort(blocked.begin(), blocked.end(), [](const auto &x, const auto &y) { return x.second - x.first > y.second - y.first; });
      // The pieces that move the stretch [a - m, b + m] by s, with its joins; false when the shape is not possible.
      // An end within 0.3 mm of the run's end reaches it: with `pin` false that end of the run moves by slide's
      // rules; with `pin` true (for an end at a junction slide cannot move) the run's end stays and a
      // perpendicular join of length |s| (hidden in the copper) leads to the moved stretch.
      auto build = [&](int64_t a, int64_t b, int64_t s, int64_t m, bool pin_front, bool pin_back, Slide &out,
                       std::vector<std::pair<pcbdc_point, pcbdc_point>> &joins) {
        const int64_t dd = std::llabs(s);
        int64_t A = a - m, B = b + m;
        const bool front_end = A - dd < 300'000, back_end = B + dd > L - 300'000;
        if (front_end) A = 0;
        if (back_end) B = L;
        const int open = ((!front_end || pin_front) ? 1 : 0) | ((!back_end || pin_back) ? 2 : 0);
        if (A >= B || !open) return false;   // the whole run: shift_runs' own business
        Run sub{{}, {point(A)}, r.u, r.net, r.layers};
        for (size_t q = 0; q < k; ++q)
          if (at_t[q + 1] > A && at_t[q] < B) {
            sub.trk.push_back(r.trk[q]);
            if (at_t[q + 1] < B) sub.pts.push_back(r.pts[q + 1]);
          }
        sub.pts.push_back(point(B));
        if (sub.trk.size() + 1 != sub.pts.size() || !slide(sub, s, out, {}, open)) return false;
        joins.clear();
        auto gone = [&](uint32_t i) {
          if (std::find(out.gone.begin(), out.gone.end(), i) == out.gone.end()) out.gone.push_back(i);
        };
        if (open & 1) {
          const auto from = front_end ? 0 : A - dd;
          for (size_t q = 0; q < k; ++q)
            if (at_t[q + 1] > from && at_t[q] < A) {
              gone(r.trk[q]);
              if (at_t[q] < from) out.fresh.push_back({r.pts[q].x, r.pts[q].y, point(from).x, point(from).y, all[r.trk[q]].width_nm, 0, r.net, r.layers});
            }
          joins.push_back({point(from), out.a});
          out.fresh.push_back({point(from).x, point(from).y, out.a.x, out.a.y, width_at(A), 0, r.net, r.layers});
        }
        if (open & 2) {
          const auto to = back_end ? L : B + dd;
          for (size_t q = 0; q < k; ++q)
            if (at_t[q + 1] > B && at_t[q] < to) {
              gone(r.trk[q]);
              if (at_t[q + 1] > to) out.fresh.push_back({point(to).x, point(to).y, r.pts[q + 1].x, r.pts[q + 1].y, all[r.trk[q]].width_nm, 0, r.net, r.layers});
            }
          joins.push_back({out.b, point(to)});
          out.fresh.push_back({out.b.x, out.b.y, point(to).x, point(to).y, width_at(std::max<int64_t>(B - 1, 0)), 0, r.net, r.layers});
        }
        return true;
      };
      // Widest ladder width (or preferred) at which the line and joins are clear; 0 if none.
      auto widest = [&](pcbdc_point a, pcbdc_point b, const std::vector<std::pair<pcbdc_point, pcbdc_point>> &joins) -> int64_t {
        for (int step = 4; step > 0; --step) {
          const auto w = lo + (preferred - lo) * step / 4;
          bool ok = e.clear(a, b, r.layers, w, r.net);
          // A join may stay at the width it is laid with (that of the run where it leaves): it lies against
          // the unmoved run, which is no wider there.
          for (size_t j = 0; ok && j < joins.size(); ++j)
            ok = e.clear(joins[j].first, joins[j].second, r.layers, w, r.net) ||
                 e.clear(joins[j].first, joins[j].second, r.layers, width_at(std::clamp<int64_t>(
                     (joins[j].first.x - p0.x) * r.u.x + (joins[j].first.y - p0.y) * r.u.y, 0, L - 1)), r.net);
          if (ok) return w;
        }
        return 0;
      };
      for (const auto &[a, b] : blocked) {
        if (b - a < 500'000) continue;
        const int64_t here = widest(point(a), point(b), {});
        Slide best;
        int64_t best_width = here;
        for (int64_t step = 1; step <= 10; ++step)
          for (int64_t sign : {1, -1})
            for (int64_t m = 0; m <= 600'000; m += 100'000) {
              Slide trial;
              std::vector<std::pair<pcbdc_point, pcbdc_point>> joins;
              const int64_t sv = sign * step * 50'000;
              if (!build(a, b, sv, m, false, false, trial, joins) && !build(a, b, sv, m, true, false, trial, joins) &&
                  !build(a, b, sv, m, false, true, trial, joins) && !build(a, b, sv, m, true, true, trial, joins))
                continue;
              const auto w = widest(trial.a, trial.b, joins);
              if (w >= preferred && swap_rails(trial.gone, trial.fresh)) {
                ++shifted_stretches, shifted_mm += length(trial.a, trial.b) / 1e6;
                return true;
              }
              if (w > best_width) best = trial, best_width = w;
            }
        if (best_width > here && swap_rails(best.gone, best.fresh)) {
          ++shifted_stretches, shifted_mm += length(best.a, best.b) / 1e6;
          return true;
        }
      }
      return false;
    };
    // ---- Step 2r-A: shift_runs ----
    // A straight run with a piece below the preferred width that is not clear at the preferred width where it
    // lies tries offsets of 0.1 to 0.5 mm, nearest first, both sides. The first offset at which the whole run is
    // clear wins; failing that, an offset that saves at least 0.4 mm and a fifth of the blocked length (part of
    // it is often a pad end no offset helps; a smaller gain is not worth moving copper for). The run keeps its
    // widths here; widen_runs widens it.
    auto shift_runs = [&] {
      mark_light();
      const auto count = uint32_t(all.size());
      std::vector<uint8_t> seen(count, 0);
      for (uint32_t t = 0; t < count; ++t) {
        if (dead[t] || seen[t] || !rail_track(t) || !octilinear({all[t].x1, all[t].y1}, {all[t].x2, all[t].y2})) continue;
        deadline.check();
        const auto r = walk(t, 0);
        for (auto i : r.trk) if (i < count) seen[i] = 1;
        if (r.u.x && r.u.y) continue;
        const auto preferred = preferred_of(r.net);
        bool narrow = false, lit = false;
        for (auto i : r.trk) narrow |= all[i].width_nm < preferred, lit |= is_light(i);
        if (lit) continue;
        if (!narrow || e.clear(r.pts.front(), r.pts.back(), r.layers, preferred, r.net)) continue;
        const double here = blocked_length(r.pts.front(), r.pts.back(), r.layers, preferred, r.net);
        // Partial gains, ranked by blocked length left plus the offset (0.1 mm of shift weighs as much as
        // 0.1 mm of neck), so a near shift wins over a far one that gains about the same; the first ranked
        // candidate whose pieces are clear is taken.
        std::vector<std::tuple<double, int64_t, Slide>> partial;
        bool done = false;
        for (int64_t k = 1; k <= 5 && !done; ++k)
          for (int64_t sign : {1, -1}) {
            Slide trial;
            if (!slide(r, sign * k * 100'000, trial)) continue;
            const double left = blocked_length(trial.a, trial.b, r.layers, preferred, r.net);
            if (left == 0 && swap_rails(trial.gone, trial.fresh)) {
              ++shifted_runs, shifted_mm += length(trial.a, trial.b) / 1e6;
              done = true;
              break;
            }
            if (here - left >= std::max(400'000.0, here / 5)) partial.push_back({left + double(k) * 100'000, sign * k, std::move(trial)});
          }
        if (!done && shift_stretch(r)) done = true;   // a blocked stretch moves over before the whole run does
        std::stable_sort(partial.begin(), partial.end(), [](const auto &x, const auto &y) { return std::get<0>(x) < std::get<0>(y); });
        for (auto &[score, offset, trial] : partial) {
          if (done) break;
          if (swap_rails(trial.gone, trial.fresh)) ++shifted_runs, shifted_mm += length(trial.a, trial.b) / 1e6, done = true;
        }
      }
    };
    // ---- Step 2r-B: widen_runs ----
    // Works on paths (walk mode 2: octilinear pieces through plain joints, bends included). Each piece is cut
    // into parts clear at the preferred width and blocked ones (bisecting down to 0.2 mm). Each blocked part
    // gets the widest of lo + 3/4, 2/4, 1/4 of (preferred - lo) above its base (original) width that is clear
    // there, else its base width; lo is the net's width (the narrowest piece of the path if that is less), so
    // a second pass lands on the same ladder. Spans of equal width are then merged away, shortest first, when they are short: one
    // with no wider neighbour (a blip between necks, or a wide end of the path) takes the widest narrower
    // neighbour's width, one between a wider and a narrower neighbour (a stair) takes the narrower one's. Short
    // means under twice the preferred width, except for a blip at the full preferred width, which goes only
    // under 1.5 preferred widths (it is copper at full width; a longer one is worth its two steps). A span with
    // no narrower neighbour is a neck itself and stays. Narrowing is always clear, so merged widths need no new
    // test. A path so has one width change into each obstacle and one out of it.
    auto widen_runs = [&] {
      mark_light();
      const auto count = uint32_t(all.size());
      std::vector<uint8_t> seen(count, 0);
      for (uint32_t t = 0; t < count; ++t) {
        if (dead[t] || seen[t] || !rail_track(t) || !octilinear({all[t].x1, all[t].y1}, {all[t].x2, all[t].y2})) continue;
        deadline.check();
        if (is_light(t)) continue;
        const auto r = walk(t, 2);
        for (auto i : r.trk) if (i < count) seen[i] = 1;
        const auto preferred = preferred_of(r.net);
        int64_t lo = d->nets()->Get(uint32_t(r.net))->width_nm();   // the ladder's foot: the net's width
        for (auto i : r.trk) lo = lo > 0 ? std::min(lo, all[i].width_nm) : all[i].width_nm;
        struct Piece { pcbdc_point a, b; int64_t base, width; bool clear; };
        std::vector<Piece> parts;
        std::function<void(pcbdc_point, pcbdc_point, int64_t)> cut = [&](pcbdc_point a, pcbdc_point b, int64_t w) {
          if (e.clear(a, b, r.layers, preferred, r.net)) return parts.push_back({a, b, w, 0, true});
          if (length(a, b) >= 400'000) {
            const pcbdc_point mid{a.x + (b.x - a.x) / 2, a.y + (b.y - a.y) / 2};
            cut(a, mid, w);
            return cut(mid, b, w);
          }
          parts.push_back({a, b, w, 0, false});
        };
        bool narrow = false;
        for (size_t q = 0; q < r.trk.size(); ++q) {
          const auto w = all[r.trk[q]].width_nm;
          if (w >= preferred) parts.push_back({r.pts[q], r.pts[q + 1], w, 0, true});
          else cut(r.pts[q], r.pts[q + 1], w), narrow = true;
        }
        if (!narrow) continue;
        for (auto &p : parts) {
          if (p.clear) { p.width = std::max(preferred, p.base); continue; }
          p.width = p.base;
          for (int step = 3; step > 0; --step) {
            const auto w = lo + (preferred - lo) * step / 4;
            if (w > p.base && e.clear(p.a, p.b, r.layers, w, r.net)) { p.width = w; break; }
          }
        }
        struct Span { size_t from, to; int64_t width; double nm; };
        std::vector<Span> spans;
        auto respan = [&] {
          spans.clear();
          for (size_t i = 0; i < parts.size(); ++i)
            if (!spans.empty() && spans.back().width == parts[i].width) spans.back().to = i + 1, spans.back().nm += length(parts[i].a, parts[i].b);
            else spans.push_back({i, i + 1, parts[i].width, length(parts[i].a, parts[i].b)});
        };
        respan();
        for (;;) {
          size_t pick = spans.size();
          for (size_t k = 0; spans.size() > 1 && k < spans.size(); ++k) {
            // -1: the path ends there (pad, junction, a piece that is not octilinear): neither wider nor narrower.
            const int64_t w = spans[k].width, left = k ? spans[k - 1].width : -1, right = k + 1 < spans.size() ? spans[k + 1].width : -1;
            const bool wider = left > w || right > w, narrower = (left >= 0 && left < w) || (right >= 0 && right < w);
            if (!narrower || spans[k].nm >= (!wider && w >= preferred ? 1.5 : 2.0) * double(preferred)) continue;
            if (pick == spans.size() || spans[k].nm < spans[pick].nm) pick = k;
          }
          if (pick == spans.size()) break;
          int64_t target = 0;
          for (auto k : {pick - 1, pick + 1})
            if (k < spans.size() && spans[k].width < spans[pick].width) target = std::max(target, spans[k].width);
          for (auto i = spans[pick].from; i < spans[pick].to; ++i) parts[i].width = target;
          ++necks_merged;
          respan();
        }
        std::vector<pcbdc_copper> out;
        bool any = false;
        for (const auto &p : parts) {
          any |= p.width != p.base;
          const auto h = heading(p.a, p.b);
          if (!out.empty() && out.back().width_nm == p.width && same({out.back().x2, out.back().y2}, p.a) &&
              same(heading({out.back().x1, out.back().y1}, p.a), h))
            out.back().x2 = p.b.x, out.back().y2 = p.b.y;
          else out.push_back({p.a.x, p.a.y, p.b.x, p.b.y, p.width, 0, r.net, r.layers});
        }
        double narrow_here = 0, wide_here = 0;
        for (const auto &m : out)
          (m.width_nm < preferred ? narrow_here : wide_here) += length({m.x1, m.y1}, {m.x2, m.y2}) / 1e6;
        const bool swapped = any && swap_rails(r.trk, out);
        if (swapped) {
          ++widened;
          widened_mm += wide_here;
          for (const auto &m : out) necks += m.width_nm < preferred;
        } else {
          narrow_here = 0;
          for (auto i : r.trk)
            if (all[i].width_nm < preferred) narrow_here += length({all[i].x1, all[i].y1}, {all[i].x2, all[i].y2}) / 1e6;
        }
        narrow_mm += narrow_here;
      }
    };
    if (polish_rails) index_rails(), mark_light();
    // ---- Step 2: widen ----
    const auto count = uint32_t(all.size());
    for (uint32_t i = 0; i < count; ++i) {
      if (!movable(i)) continue;
      const auto m = all[i];
      if (pair_net[uint32_t(m.net)]) continue; // pair tracks keep their width
      if (polish_rails && rail_net[uint32_t(m.net)] && (is_light(i) || octilinear({m.x1, m.y1}, {m.x2, m.y2}))) continue; // done in 2r
      const auto preferred = d->nets()->Get(uint32_t(m.net))->preferred_width_nm();
      if (preferred <= m.width_nm) continue;
      if ((i & 63) == 0) deadline.check();
      std::vector<pcbdc_copper> out;
      bool any = false;
      auto emit = [&](pcbdc_point a, pcbdc_point b, int64_t w) {
        any |= w != m.width_nm;
        if (!out.empty() && out.back().width_nm == w && out.back().x2 == a.x && out.back().y2 == a.y) {
          out.back().x2 = b.x;
          out.back().y2 = b.y;
        } else
          out.push_back({a.x, a.y, b.x, b.y, w, 0, m.net, m.layers});
      };
      std::function<void(pcbdc_point, pcbdc_point)> grow = [&](pcbdc_point a, pcbdc_point b) {
        if (e.clear(a, b, m.layers, preferred, m.net)) return emit(a, b, preferred);
        if (length(a, b) >= 800'000 && octilinear(a, b)) {
          const pcbdc_point mid{a.x + (b.x - a.x) / 2, a.y + (b.y - a.y) / 2};
          grow(a, mid);
          return grow(mid, b);
        }
        // Blocked piece (normally the pad end): the widest of a short ladder.
        for (int step = 3; step > 0; --step) {
          const auto width = m.width_nm + (preferred - m.width_nm) * step / 4;
          if (width > m.width_nm && e.clear(a, b, m.layers, width, m.net)) return emit(a, b, width);
        }
        emit(a, b, m.width_nm);
      };
      grow({m.x1, m.y1}, {m.x2, m.y2});
      if (!any) {
        narrow_mm += length({m.x1, m.y1}, {m.x2, m.y2}) / 1e6;
        continue;
      }
      kill(i);
      for (const auto &piece : out) {
        put(piece);
        const auto mm = length({piece.x1, piece.y1}, {piece.x2, piece.y2}) / 1e6;
        if (piece.width_nm == m.width_nm) narrow_mm += mm, ++necks;
        else widened_mm += mm;
      }
      ++widened;
    }
    // ---- Step 2r-C: tidy ----
    // straighten_rails: step 1 again over chains of equal width (widening changed widths and made new joints),
    // with swap_rails as the test, so a pad or branch met along the chain must still be met. A narrow chain is
    // not straightened where that leaves more of it blocked at the preferred width than before.
    auto straighten_rails = [&] {
      const auto count = uint32_t(all.size());
      std::vector<uint8_t> seen(count, 0);
      for (uint32_t t = 0; t < count; ++t) {
        if (dead[t] || seen[t] || !rail_track(t)) continue;
        deadline.check();
        const auto c = walk(t, 1);
        for (auto i : c.trk) if (i < count) seen[i] = 1;
        const auto k = c.trk.size();
        if (k < 2) continue;
        const auto &pts = c.pts;
        std::vector<double> along(k + 1, 0);
        for (size_t q = 0; q < k; ++q) along[q + 1] = along[q] + length(pts[q], pts[q + 1]);
        const auto width = all[c.trk[0]].width_nm, preferred = preferred_of(c.net);
        auto forward = [](pcbdc_point u, pcbdc_point v, pcbdc_point w, pcbdc_point z) {
          return (v.x - u.x) * (z.x - w.x) + (v.y - u.y) * (z.y - w.y) >= 0;
        };
        for (size_t i = 0; i + 1 < k;) {
          bool done = false;
          for (size_t j = std::min(k - 1, i + 48); j > i && !done; --j) {
            const auto a = pts[i], b = pts[j + 1];
            if (same(a, b)) continue;
            const auto dx = b.x - a.x, dy = b.y - a.y;
            std::vector<std::vector<pcbdc_point>> options;
            if (octilinear(a, b))
              options.push_back({a, b});
            else {
              const auto m = std::min(std::llabs(dx), std::llabs(dy));
              const int64_t sx = dx < 0 ? -1 : 1, sy = dy < 0 ? -1 : 1;
              options.push_back({a, {a.x + sx * m, a.y + sy * m}, b});
              options.push_back({a, {b.x - sx * m, b.y - sy * m}, b});
            }
            for (const auto &r : options) {
              if (r.size() - 1 >= j - i + 1) continue;
              double fresh_length = 0;
              for (size_t q = 1; q < r.size(); ++q) fresh_length += length(r[q - 1], r[q]);
              if (fresh_length > (along[j + 1] - along[i]) * 1.02 + 1000) continue;
              if (i && !forward(pts[i - 1], pts[i], r[0], r[1])) continue;
              if (j + 2 < pts.size() && !forward(r[r.size() - 2], r.back(), pts[j + 1], pts[j + 2])) continue;
              if (width < preferred) {   // never trade width the run could have for a shorter path
                double was = 0, now = 0;
                for (size_t q = i; q <= j; ++q) was += blocked_length(pts[q], pts[q + 1], c.layers, preferred, c.net);
                for (size_t q = 1; q < r.size(); ++q) now += blocked_length(r[q - 1], r[q], c.layers, preferred, c.net);
                if (now > was + 1000) continue;
              }
              std::vector<pcbdc_copper> fresh;
              for (size_t q = 1; q < r.size(); ++q) fresh.push_back({r[q - 1].x, r[q - 1].y, r[q].x, r[q].y, width, 0, c.net, c.layers});
              if (!swap_rails(std::vector<uint32_t>(c.trk.begin() + i, c.trk.begin() + j + 1), fresh)) continue;
              straightened += uint32_t(j - i + 1 - (r.size() - 1));
              ++runs;
              done = true;
              i = j + 1;
              break;
            }
          }
          if (!done) ++i;
        }
      }
    };
    // align_junctions: a horizontal or vertical run R ends at J, and from J a jog of short pieces (each shorter
    // than the preferred width, through plain joints) leads to a point F where a track parallel to R continues,
    // less than the preferred width off R's line. R slides onto that line (slide, by exactly the offset; other
    // tracks at J must be perpendicular and follow), the jog goes, and one straight connector along R's line
    // joins the moved end to F (at the wider of the two widths if clear, else the narrower). If R cannot move,
    // the parallel run at F tries the same towards J. Shorter run first.
    auto align_junctions = [&] {
      const auto count = uint32_t(all.size());
      std::vector<uint8_t> seen(count, 0);
      for (uint32_t t = 0; t < count; ++t) {
        if (dead[t] || seen[t] || !rail_track(t) || !octilinear({all[t].x1, all[t].y1}, {all[t].x2, all[t].y2})) continue;
        deadline.check();
        const auto r = walk(t, 0);
        for (auto i : r.trk) if (i < count) seen[i] = 1;
        if (r.u.x && r.u.y) continue;
        const auto preferred = preferred_of(r.net);
        const pcbdc_point n{-r.u.y, r.u.x};
        bool done = false;
        for (int end = 0; end < 2 && !done; ++end) {
          const auto J = end ? r.pts.back() : r.pts.front();
          const auto mine = end ? r.trk.back() : r.trk.front();
          if (blocked_at(r.net, r.layers, J)) continue;
          auto starts = ends_at(r.net, r.layers, J);
          std::erase(starts, mine);
          for (auto first : starts) {
            if (done || dead[first] || dead[mine]) break;
            // Follow the jog.
            std::vector<uint32_t> chain;
            pcbdc_point p = J, F{};
            uint32_t other = none, c = first;
            for (int k = 0; k < 12 && other == none; ++k) {
              const auto q = far(c, p);
              if (length(p, q) >= double(preferred) || std::find(chain.begin(), chain.end(), c) != chain.end() ||
                  std::find(r.trk.begin(), r.trk.end(), c) != r.trk.end())
                break;
              chain.push_back(c);
              p = q;
              auto list = ends_at(r.net, r.layers, p);
              std::erase(list, c);
              const int64_t off = (p.x - J.x) * n.x + (p.y - J.y) * n.y, along = (p.x - J.x) * r.u.x + (p.y - J.y) * r.u.y;
              for (auto o : list) {
                const auto h = heading(p, far(o, p));
                if (octilinear(p, far(o, p)) && !(h.x * n.x + h.y * n.y) && off && std::llabs(off) < preferred &&
                    std::llabs(along) < preferred && std::find(r.trk.begin(), r.trk.end(), o) == r.trk.end()) {
                  other = o, F = p;
                  break;
                }
              }
              if (other != none || list.size() != 1 || blocked_at(r.net, r.layers, p)) break;
              c = list[0];
            }
            if (other == none) continue;
            const auto r2 = walk(other, 0);
            if (!same(r2.pts.front(), F) && !same(r2.pts.back(), F)) continue;
            const int64_t off = (F.x - J.x) * n.x + (F.y - J.y) * n.y;
            // (run to move, its end, the fixed point, shift)
            std::vector<std::tuple<const Run *, pcbdc_point, pcbdc_point, int64_t>> tries{{&r, J, F, off}, {&r2, F, J, -off}};
            double l1 = 0, l2 = 0;
            for (size_t q = 1; q < r.pts.size(); ++q) l1 += length(r.pts[q - 1], r.pts[q]);
            for (size_t q = 1; q < r2.pts.size(); ++q) l2 += length(r2.pts[q - 1], r2.pts[q]);
            if (l2 < l1) std::swap(tries[0], tries[1]);
            for (const auto &[run, from, to, shift] : tries) {
              if (done) break;
              Slide trial;
              const pcbdc_point rn{-run->u.y, run->u.x};
              const int64_t s = shift * (rn.x * n.x + rn.y * n.y);   // the same offset along this run's normal
              if (!slide(*run, s, trial, chain)) continue;
              const auto moved = same(run->pts.front(), from) ? trial.a : trial.b;
              const auto away = same(run->pts.front(), from) ? run->u : pcbdc_point{-run->u.x, -run->u.y};
              const auto h = heading(moved, to);
              if (!same(moved, to) && (h.x != -away.x || h.y != -away.y)) continue;
              trial.gone.insert(trial.gone.end(), chain.begin(), chain.end());
              const auto wa = all[mine].width_nm, wb = all[other].width_nm;
              bool ok = false;
              for (auto w : {std::max(wa, wb), std::min(wa, wb)}) {
                auto fresh = trial.fresh;
                if (!same(moved, to)) fresh.push_back({moved.x, moved.y, to.x, to.y, w, 0, r.net, r.layers});
                if ((ok = swap_rails(trial.gone, fresh))) break;
              }
              if (ok) ++junctions_aligned, done = true;
            }
          }
        }
      }
    };
    // tidy_joints: a rail piece under 0.3 mm goes, when one of these keeps everything clear, octilinear and
    // joined (swap_rails), tried in this order:
    //  - overlap (any length): when a longer collinear track leaves the same end in the same direction (a moved
    //    run's join can fold back over the track it came from), the two become end to end: the shared part at
    //    the wider width (the union of what was there), the rest at the longer one's width.
    //  - a stub: one end has no other track ending there. It is dropped; whatever it reached (normally its pad,
    //    which the track before it already overlaps) must still be reached without it, so a needed entry stays.
    //  - merge: no via or fixed copper at one end; the tracks there are moved to the other end (a pad there
    //    must stay touched, like everything else).
    //  - corner: one track at each end, not parallel; both are extended (or cut back) to where their lines
    //    cross and the piece between them, a small chamfer or jog, goes.
    // A piece that cannot change cleanly stays.
    auto tidy_joints = [&] {
      const auto count = uint32_t(all.size());
      for (uint32_t s = 0; s < count; ++s) {
        if (dead[s] || !rail_track(s)) continue;
        deadline.check();
        const auto m = all[s];
        const pcbdc_point p1{m.x1, m.y1}, p2{m.x2, m.y2};
        bool folded = false;   // a collinear track leaves the same end in the same direction and reaches further
        for (auto p : {p1, p2})
          for (auto o : ends_at(m.net, m.layers, p)) {
            if (folded || o == s || !same(heading(p, far(o, p)), heading(p, far(s, p))) || length(p, far(o, p)) <= length(p1, p2)) continue;
            const auto q = far(s, p), r2 = far(o, p);
            folded = swap_rails({s, o}, {{p.x, p.y, q.x, q.y, std::max(m.width_nm, all[o].width_nm), 0, m.net, m.layers},
                                         {q.x, q.y, r2.x, r2.y, all[o].width_nm, 0, m.net, m.layers}});
          }
        if (folded) continue;
        if (length(p1, p2) >= 300'000) continue;
        auto others1 = ends_at(m.net, m.layers, p1), others2 = ends_at(m.net, m.layers, p2);
        std::erase(others1, s);
        std::erase(others2, s);
        bool done = false;
        if (others1.empty() != others2.empty())   // a stub
          done = swap_rails({s}, {});
        for (int end = 0; end < 2 && !done; ++end) {   // merge
          const auto J = end ? p2 : p1, F = end ? p1 : p2;
          const auto &others = end ? others2 : others1;
          if (others.empty() || blocked_at(m.net, m.layers, J, false)) continue;
          std::vector<uint32_t> gone{s};
          std::vector<pcbdc_copper> fresh;
          bool ok = true;
          for (auto o : others) {
            const auto q = far(o, J);
            gone.push_back(o);
            if (same(q, F)) continue;
            ok &= octilinear(F, q);
            fresh.push_back({F.x, F.y, q.x, q.y, all[o].width_nm, 0, m.net, m.layers});
          }
          done = ok && swap_rails(gone, fresh);
        }
        if (!done && others1.size() == 1 && others2.size() == 1 && others1[0] != others2[0] &&
            !blocked_at(m.net, m.layers, p1, false) && !blocked_at(m.net, m.layers, p2, false)) {   // corner
          const auto a = others1[0], b = others2[0];
          const auto qa = far(a, p1), qb = far(b, p2);
          const auto ha = heading(qa, p1), hb = heading(qb, p2);
          const int64_t det = hb.x * ha.y - ha.x * hb.y, dx = qb.x - qa.x, dy = qb.y - qa.y;
          const int64_t num = hb.x * dy - hb.y * dx;   // qa + t ha = qb + u hb
          if (octilinear(qa, p1) && octilinear(qb, p2) && det && num % det == 0) {
            const auto t = num / det;
            const pcbdc_point x{qa.x + t * ha.x, qa.y + t * ha.y};
            const auto ga = heading(qa, x), gb = heading(qb, x);
            if (!same(x, qa) && !same(x, qb) && same(ga, ha) && same(gb, hb))
              done = swap_rails({s, a, b}, {{qa.x, qa.y, x.x, x.y, all[a].width_nm, 0, m.net, m.layers},
                                            {x.x, x.y, qb.x, qb.y, all[b].width_nm, 0, m.net, m.layers}});
          }
        }
        short_removed += done;
      }
    };
    // Order: tidy, then two rounds of shift, widen, tidy. Tidying first, on copper still at its routed width,
    // frees run ends (a removed jog leaves a 45 degree neighbour the joint can slide along) while there is the
    // most room; the second round shifts and widens what the first could not.
    auto tidy = [&] {
      straighten_rails();
      align_junctions();
      tidy_joints();
      straighten_rails();
    };
    if (polish_rails) {
      index_rails();
      tidy();
      for (int round = 0; round < 2; ++round) {
        shift_runs();
        widen_runs();
        tidy();
      }
    }
    // ---- Step 2b: upsize ----
    // The router lays every via at the board's signal size, because routing with large vias
    // leaves many more connections open around power parts. Here each via of a
    // net with a larger size in option NET_VIAS (the board's via current table) is replaced by that size
    // wherever it is clear; the rest stay small and are left to the stitcher.
    {
      const auto count = uint32_t(all.size());
      for (uint32_t v = 0; v < count; ++v) {
        if (dead[v] || !all[v].drill_nm || protected_keys.contains(copper_key(all[v]))) continue;
        const auto via = all[v];
        const auto size = net_via(d, uint32_t(via.net));
        if (size.second <= via.drill_nm) continue;
        deadline.check();
        kill(v);
        const pcbdc_point c{via.x1, via.y1};
        // The table size, else the largest step down that fits (drill and pad shrink together by 50 um).
        bool done = false;
        for (int64_t drill = size.second, pad_size = size.first; !done && drill > via.drill_nm; drill -= 50'000, pad_size -= 100'000) {
          if (pad_size <= via.width_nm) break;
          const pcbdc_copper big{c.x, c.y, c.x, c.y, pad_size, drill, via.net, via.layers};
          bool ok = e.clear(c, c, via.layers, pad_size, via.net, drill);
          for (auto j = candidate.db->net_offsets[uint32_t(via.net)]; ok && j < candidate.db->net_offsets[uint32_t(via.net) + 1]; ++j) {
            const auto pad = candidate.db->net_pads[j];
            // A larger land must not newly touch a surface pad it only passed beside.
            ok = d->pads()->Get(pad)->drill() || !copper_pad_contact(candidate, pad, big) || copper_pad_contact(candidate, pad, via);
          }
          if (!ok) continue;
          put(big);
          ++(drill == size.second ? upsized : upsized_partly);
          done = true;
        }
        if (!done) {
          dead[v] = 0, e.copper_enabled[v] = 1;
          ++upsize_blocked;
        }
      }
    }
    // ---- Step 3: stitch ----
    const auto total = uint32_t(all.size());
    std::map<std::tuple<int32_t, int64_t, int64_t>, std::vector<uint32_t>> at;
    for (uint32_t i = 0; i < total; ++i) {
      const auto &m = all[i];
      if (dead[i] || m.drill_nm) continue;
      at[{m.net, m.x1, m.y1}].push_back(i);
      at[{m.net, m.x2, m.y2}].push_back(i);
    }
    for (uint32_t v = 0; v < total; ++v) {
      const auto via = all[v];
      if (dead[v] || !via.drill_nm) continue;
      const int64_t pitch = via.width_nm + 150'000; // twins match the via they double (upsized or not)
      const auto net = d->nets()->Get(uint32_t(via.net));
      if (net->preferred_width_nm() < 500'000) continue;
      const bool stitch_trace = pcbdc::option("STITCH_TRACE") && net->preferred_width_nm() >= 1'000'000;
      auto why = [&](const char *reason) {
        if (stitch_trace)
          std::fprintf(stderr, "stitch-trace %s via (%.2f,%.2f): %s\n", net->name()->c_str(), double(via.x1) / 1e6, double(via.y1) / 1e6, reason);
      };
      auto it = at.find({via.net, via.x1, via.y1});
      if (it == at.end()) { why("no track ends on the via centre"); continue; }
      deadline.check();
      const pcbdc_point c{via.x1, via.y1};
      uint32_t best = none;
      std::map<uint32_t, int64_t> layer_width;
      for (auto t : it->second) {
        const auto &m = all[t];
        layer_width[m.layers] = std::max(layer_width[m.layers], m.width_nm);
        const auto q = m.x1 == c.x && m.y1 == c.y ? pcbdc_point{m.x2, m.y2} : pcbdc_point{m.x1, m.y1};
        if (m.width_nm >= 500'000 && octilinear(c, q) && length(c, q) >= double(pitch) &&
            (best == none || m.width_nm > all[best].width_nm))
          best = t;
      }
      // A same-net track running straight over the via centre (not ending there) also serves the via on its
      // layer. Without counting it, such a via looks as if it had tracks on one layer only and gets no twin.
      for (uint32_t t = 0; t < total; ++t) {
        const auto &m = all[t];
        if (dead[t] || m.drill_nm || m.net != via.net || !(m.layers & via.layers) ||
            (m.x1 == c.x && m.y1 == c.y) || (m.x2 == c.x && m.y2 == c.y))
          continue;
        const double dx = double(m.x2 - m.x1), dy = double(m.y2 - m.y1), len2 = dx * dx + dy * dy;
        if (len2 <= 0)
          continue;
        const double u = std::clamp(((c.x - m.x1) * dx + (c.y - m.y1) * dy) / len2, 0.0, 1.0);
        if (std::hypot(double(m.x1) + u * dx - double(c.x), double(m.y1) + u * dy - double(c.y)) <= 1000.0)
          layer_width[m.layers] = std::max(layer_width[m.layers], m.width_nm);
      }
      if (layer_width.size() < 2 && !planes[uint32_t(via.net)]) { why("tracks on one layer only"); continue; }
      // Up to option STITCH_VIAS parallel vias per trunk via (0 to 4; 4 when the option is not set; the value
      // is read once per process): one barrel of 0.25 mm drill is good for about 0.9 A, and a power trunk
      // can carry more. Sites, in order:
      // one pitch along each wide track at the via (the twin then sits on that track and needs links
      // on the other layers only), then one pitch to either side of the widest track (links on all layers).
      static const int want = [] { const char *v = pcbdc::option("STITCH_VIAS"); return v ? std::clamp(std::atoi(v), 0, 4) : 4; }();
      struct Site { pcbdc_point s; uint32_t on; };
      std::vector<Site> sites;
      auto offset = [&](double ux, double uy) {
        const double norm = std::hypot(ux, uy);
        return pcbdc_point{c.x + std::llround(ux / norm * double(pitch) / 1000) * 1000, c.y + std::llround(uy / norm * double(pitch) / 1000) * 1000};
      };
      // Sites: toward each attached track first, then the other octilinear directions. Every twin gets
      // its own link to the via on each layer the via serves, so the tracks at the via may be short
      // corner pieces (most trunk vias sit at a bend, where no straight track one via pitch long exists).
      for (auto t : it->second) {
        const auto &m = all[t];
        const auto q = m.x1 == c.x && m.y1 == c.y ? pcbdc_point{m.x2, m.y2} : pcbdc_point{m.x1, m.y1};
        if (q.x != c.x || q.y != c.y)
          sites.push_back({offset(double(q.x - c.x), double(q.y - c.y)), 0});
      }
      for (auto [ux, uy] : {std::pair{1.0, 0.0}, {0.0, 1.0}, {-1.0, 0.0}, {0.0, -1.0}, {1.0, 1.0}, {-1.0, 1.0}, {-1.0, -1.0}, {1.0, -1.0}})
        sites.push_back({offset(ux, uy), 0});
      // Second ring, two pitches out (1.3 mm; the audit counts same-net vias within 1.5 mm as parallel),
      // for vias hemmed in at one pitch.
      for (auto [ux, uy] : {std::pair{1.0, 0.0}, {0.0, 1.0}, {-1.0, 0.0}, {0.0, -1.0}, {1.0, 1.0}, {-1.0, 1.0}, {-1.0, -1.0}, {1.0, -1.0}}) {
        const auto one = offset(ux, uy);
        sites.push_back({{2 * one.x - c.x, 2 * one.y - c.y}, 0});
      }
      // And the sixteen knight-move sites between the rings (about 1.45 mm out), for vias boxed in on the axes.
      for (auto [ux, uy] : {std::pair{2.0, 1.0}, {1.0, 2.0}, {-1.0, 2.0}, {-2.0, 1.0}, {-2.0, -1.0}, {-1.0, -2.0}, {1.0, -2.0}, {2.0, -1.0}})
        sites.push_back({{c.x + std::llround(ux * double(pitch) / 1000) * 1000, c.y + std::llround(uy * double(pitch) / 1000) * 1000}, 0});
      int added = 0;
      std::vector<pcbdc_point> used;
      for (const auto &site : sites) {
        if (added >= want) break;
        const auto s = site.s;
        bool ok = true;
        for (const auto &u : used)
          ok = ok && length(u, s) >= double(pitch) * 0.95;
        // A twin takes the net's table size (option NET_VIAS) where that clears, else the size of the via it
        // doubles: a trunk via the upsize step could not enlarge still gets full-size parallel barrels.
        // Sites are at least one parent pitch apart, which keeps drill-to-drill spacing for either size.
        pcbdc_copper twin{s.x, s.y, s.x, s.y, via.width_nm, via.drill_nm, via.net, via.layers};
        if (ok) {
          const auto full = net_via(d, uint32_t(via.net));
          bool placed_full = false;
          if (full.second > via.drill_nm) {
            const pcbdc_copper big{s.x, s.y, s.x, s.y, full.first, full.second, via.net, via.layers};
            bool fits = true;
            for (auto j = candidate.db->net_offsets[uint32_t(via.net)];
                 fits && j < candidate.db->net_offsets[uint32_t(via.net) + 1]; ++j) {
              const auto pad = candidate.db->net_pads[j];
              fits = d->pads()->Get(pad)->drill() || !copper_pad_contact(candidate, pad, big);
            }
            fits = fits && e.clear(s, s, via.layers, full.first, via.net, full.second);
            if (fits) { twin = big; placed_full = true; }
          }
          if (!placed_full) {
            for (auto j = candidate.db->net_offsets[uint32_t(via.net)];
                 ok && j < candidate.db->net_offsets[uint32_t(via.net) + 1]; ++j) {
              const auto pad = candidate.db->net_pads[j];
              ok = d->pads()->Get(pad)->drill() || !copper_pad_contact(candidate, pad, twin);
            }
            ok = ok && e.clear(s, s, via.layers, via.width_nm, via.net, via.drill_nm);
          }
        }
        for (auto [layers, width] : layer_width)
          if (ok && layers != site.on)
            ok = e.clear(s, c, layers, std::min<int64_t>(width, via.width_nm), via.net);
        if (!ok) continue;
        put(twin);
        for (auto [layers, width] : layer_width)
          if (layers != site.on)
            put({s.x, s.y, c.x, c.y, std::min<int64_t>(width, via.width_nm), 0, via.net, layers});
        used.push_back(s);
        ++added;
      ++stitched;
      }
      if (!added) why("every site blocked");
      else if (stitch_trace) why(added == 1 ? "1 twin added" : "2 twins added");
      if (false) {
      ++stitched;
      }
    }
  } catch (const Stop &) {
    truncated = true;
  }
  std::string status = "unchanged";
  // ---- Verify and store ----
  // When anything changed: build the new routing state, audit it, and require that every pad
  // group is still connected and the repair contract still holds. If so, update package and
  // access state, drop the global plan and replace the candidate's routing; if not, the whole
  // polish is dropped (status "rolled-back") and the candidate is left as it was.
  if (std::find(changed_net.begin(), changed_net.end(), uint8_t(1)) != changed_net.end()) {
    Candidate staged = candidate;
    auto state = std::make_shared<RouteState>(old);
    state->copper.clear();
    state->index = CopperGrid(*candidate.db);
    for (uint32_t i = 0; i < all.size(); ++i)
      if (!dead[i]) {
        state->index.insert(all[i], uint32_t(state->copper.size()));
        state->copper.push_back(all[i]);
      }
    auto after = audit_connectivity(staged, *state, false);
    bool kept = after->verified && after->unresolved_groups <= before->unresolved_groups &&
                after->unresolved_pads <= before->unresolved_pads;
    for (const auto &[net, pads] : before->groups) {
      (void)net;
      for (auto p : pads) kept = kept && after->components[p] == after->components[pads.front()];
    }
    if (kept && candidate.repair_contract) {
      auto contract = std::make_shared<RepairContract>(*candidate.repair_contract);
      contract->plane_copper.clear();
      for (auto m : state->copper)
        if (planes[uint32_t(m.net)]) contract->plane_copper.push_back(m);
      contract->digest = repair_contract_digest(*contract);
      staged.repair_contract = contract;
      kept = repair_contract_preserved(staged, *staged.repair_contract, *state, *after);
    }
    if (!kept)
      status = "rolled-back";
    else {
      package::bind_graph(staged, *state, after);
      package_routing_change(staged, state);
      staged.routing = state;
      if (staged.access) {
        auto access = std::make_shared<PackageAccessState>(*staged.access);
        auto release = [&](int32_t net) { return bool(changed_net[uint32_t(net)]); };
        std::erase_if(access->owned, [&](const auto &entry) { return release(entry.second.net); });
        package_access::RetainedPaths paths(staged);
        paths.initialize();
        for (auto &w : access->witnesses)
          if (release(d->pads()->Get(w.pad)->net())) {
            package_access::Terminal terminal;
            terminal.pad = w.pad;
            const bool found = paths.retained(terminal);
            w.kind = found ? terminal.kind : "uncovered";
            w.target = terminal.target;
            w.plane = terminal.plane;
            w.path.clear();
            for (auto vertex : terminal.path)
              if (vertex < np) w.path.push_back({vertex, {}});
              else w.path.push_back({none, state->copper[vertex - np]});
            w.channel.reset();
          }
        staged.access = access;
      }
      access_routing_change(staged);
      staged.global_plan.reset();
      state->guide_key.clear();
      state->flags |= PCBDC_ROUTE_RETAINED_SEED;
      Hash key;
      package::text_hash(key, old.evaluation_key);
      package::text_hash(key, "copper-polish-v1");
      physical_routing_hash(key, state);
      package::text_hash(key, access_identity(staged));
      state->evaluation_key = key.finish();
      candidate = std::move(staged);
      status = "polished";
    }
  }
  std::ostringstream out;
  out << "{\"status\":\"" << status << "\",\"requires_independent_check\":true,\"truncated\":"
      << (truncated ? "true" : "false") << ",\"objects_before\":" << nc
      << ",\"objects_after\":" << candidate.routing->copper.size()
      << ",\"straightened_runs\":" << runs << ",\"segments_saved\":" << straightened
      << ",\"widened_tracks\":" << widened << ",\"widened_mm\":" << widened_mm
      << ",\"residual_necks\":" << necks << ",\"narrow_mm\":" << narrow_mm
      << ",\"authored\":" << authored << ",\"authored_refused\":" << authored_refused << ",\"stitched_vias\":" << stitched << ",\"upsized_vias\":" << upsized << ",\"upsized_partly\":" << upsized_partly << ",\"upsize_blocked\":" << upsize_blocked << ",\"pairs_split\":" << pairs_split << ",\"pairs_refused\":" << pairs_refused
      << ",\"pair_mm\":" << pair_mm << ",\"pairs_matched\":" << pairs_matched << ",\"pair_match_refused\":" << pair_match_refused
      << ",\"pair_match_mm\":" << pair_match_mm;
  if (polish_rails) {
    // What is left on the rail nets: joints where tracks of two widths meet, and pieces under 0.3 mm.
    std::map<std::tuple<int32_t, uint32_t, int64_t, int64_t>, std::set<int64_t>> widths;
    uint32_t short_pieces = 0, width_steps = 0;
    for (const auto &m : candidate.routing->copper) {
      if (m.drill_nm || !rail_net[uint32_t(m.net)]) continue;
      widths[{m.net, m.layers, m.x1, m.y1}].insert(m.width_nm);
      widths[{m.net, m.layers, m.x2, m.y2}].insert(m.width_nm);
      short_pieces += length({m.x1, m.y1}, {m.x2, m.y2}) < 300'000;
    }
    for (const auto &[joint, set] : widths) width_steps += set.size() > 1;
    out << ",\"shifted_runs\":" << shifted_runs << ",\"shifted_stretches\":" << shifted_stretches << ",\"light_mm\":" << light_mm
        << ",\"shifted_mm\":" << shifted_mm << ",\"necks_merged\":" << necks_merged
        << ",\"junctions_aligned\":" << junctions_aligned << ",\"short_removed\":" << short_removed
        << ",\"width_steps\":" << width_steps << ",\"short_pieces\":" << short_pieces;
  }
  out << ",\"elapsed_s\":"
      << std::chrono::duration<double>(Clock::now() - start).count() << "}";
  return out.str();
}
