// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// channel::Scene: the copper a coordinated planner has currently selected, kept as blocked
// intervals per grid row so that a channel search sees up-to-date free space.
//
// Not a standalone header. channels.hpp includes it inside namespace pcbdc::native::channel,
// after Footprints, which it uses. A Scene belongs to one planner and changes as selections
// change; only the immutable ChannelResources are shared between candidates.
//
// Parts: OwnerSpan, Entry, Row, Model, Object (data); touch, ensure, changed (bookkeeping per
// width class); set (replace the copper of one task); refresh (rebuild one row); trace and via
// (the blocked intervals of a row for tracks and for vias).
struct Scene {
  struct OwnerSpan {
    int32_t lo, hi;
    uint32_t owner;
    bool operator==(const OwnerSpan &) const = default;
  };
  struct Entry {
    uint32_t object;
    int32_t lo, hi;
  };
  struct Row {
    std::vector<Entry> entries;
    std::vector<OwnerSpan> spans;
    bool dirty = true;
  };
  struct Model {
    bool ready = false;
    std::vector<Row> trace, via;
    std::vector<uint8_t> registered;
  };
  struct Object {
    pcbdc_copper copper;
    uint32_t references = 0;
  };
  const GlobalResources &r;
  const Database &db;
  Footprints &footprints;
  std::vector<Model> models;
  std::vector<Object> objects;
  std::unordered_map<Footprints::Key, uint32_t, Footprints::KeyHash> index;
  std::unordered_map<uint32_t, std::vector<uint32_t>> tasks;
  std::vector<std::unordered_set<uint32_t>> by_net;
  std::vector<uint32_t> counts;
  uint64_t rebuilt_rows = 0, reused_rows = 0, entries = 0;
  bool memory_limited = false;
  Scene(const GlobalResources &resources, const Database &database,
        Footprints &cache)
      : r(resources), db(database), footprints(cache), models(r.classes.size()),
        by_net(db.design->nets()->size()), counts(by_net.size()) {}
  void touch(uint32_t wc, uint32_t id) {
    auto &model = models[wc];
    if (model.registered.size() < objects.size())
      model.registered.resize(objects.size());
    const bool add = !model.registered[id];
    const auto c = objects[id].copper;
    for (auto cut : footprints.project(c, wc, 0))
      for (uint32_t l = 0; l < r.layers.size(); ++l)
        if (c.layers & (uint32_t(1) << r.layers[l])) {
          auto &row = model.trace[l * r.ny + cut.y];
          row.dirty = true;
          if (add) {
            if (entries >= 16'000'000) {
              memory_limited = true;
              throw PlanGeometryStop();
            }
            row.entries.push_back({id, cut.lo, cut.hi});
            ++entries;
          }
        }
    for (auto cut : footprints.project(c, wc, 1)) {
      auto &row = model.via[cut.y];
      row.dirty = true;
      if (add) {
        if (entries >= 16'000'000) {
          memory_limited = true;
          throw PlanGeometryStop();
        }
        row.entries.push_back({id, cut.lo, cut.hi});
        ++entries;
      }
    }
    model.registered[id] = 1;
  }
  void ensure(uint32_t wc) {
    auto &model = models[wc];
    if (model.ready)
      return;
    model.ready = true;
    model.trace.resize(r.layers.size() * r.ny);
    model.via.resize(r.ny);
    for (uint32_t i = 0; i < objects.size(); ++i)
      if (objects[i].references)
        touch(wc, i);
  }
  void changed(uint32_t id, bool active) {
    auto net = uint32_t(objects[id].copper.net);
    if (active)
      by_net[net].insert(id);
    else
      by_net[net].erase(id);
    for (uint32_t wc = 0; wc < models.size(); ++wc)
      if (models[wc].ready)
        touch(wc, id);
  }
  void set(uint32_t task, const std::vector<pcbdc_copper> &copper) {
    std::vector<uint32_t> next;
    next.reserve(copper.size());
    for (auto c : copper) {
      if (std::tie(c.x1, c.y1) > std::tie(c.x2, c.y2)) {
        std::swap(c.x1, c.x2);
        std::swap(c.y1, c.y2);
      }
      Footprints::Key key{0, 0, c};
      auto it = index.find(key);
      uint32_t id;
      if (it == index.end()) {
        if (objects.size() >= 1'000'000) {
          memory_limited = true;
          throw PlanGeometryStop();
        }
        id = uint32_t(objects.size());
        objects.push_back({c, 0});
        index.emplace(key, id);
      } else
        id = it->second;
      next.push_back(id);
    }
    std::sort(next.begin(), next.end());
    next.erase(std::unique(next.begin(), next.end()), next.end());
    auto &previous = tasks[task];
    size_t a = 0, b = 0;
    while (a < previous.size() || b < next.size()) {
      if (b == next.size() || (a < previous.size() && previous[a] < next[b])) {
        auto id = previous[a++];
        require(objects[id].references > 0,
                "Channel scene reference underflow");
        if (!--objects[id].references)
          changed(id, false);
      } else if (a == previous.size() || next[b] < previous[a]) {
        auto id = next[b++];
        if (!objects[id].references++)
          changed(id, true);
      } else {
        ++a;
        ++b;
      }
    }
    previous = std::move(next);
  }
  const std::vector<OwnerSpan> &refresh(Row &row) {
    if (!row.dirty) {
      ++reused_rows;
      return row.spans;
    }
    ++rebuilt_rows;
    row.dirty = false;
    row.spans.clear();
    struct Event {
      int32_t x;
      uint32_t net;
      int32_t delta;
    };
    std::vector<Event> events;
    events.reserve(row.entries.size() * 2);
    for (auto entry : row.entries)
      if (objects[entry.object].references) {
        auto net = uint32_t(objects[entry.object].copper.net);
        events.push_back({entry.lo, net, 1});
        events.push_back({entry.hi + 1, net, -1});
      }
    if (events.empty())
      return row.spans;
    std::sort(events.begin(), events.end(), [](auto a, auto b) {
      return std::tie(a.x, a.net, a.delta) < std::tie(b.x, b.net, b.delta);
    });
    uint32_t owners = 0, owner_xor = 0;
    auto previous = events.front().x;
    size_t i = 0;
    while (i < events.size()) {
      auto x = events[i].x;
      if (x > previous && owners) {
        auto owner = owners == 1 ? owner_xor : UINT32_MAX;
        if (!row.spans.empty() && row.spans.back().owner == owner &&
            row.spans.back().hi + 1 == previous)
          row.spans.back().hi = x - 1;
        else
          row.spans.push_back({previous, x - 1, owner});
      }
      while (i < events.size() && events[i].x == x) {
        auto event = events[i++];
        auto &count = counts[event.net];
        if (event.delta > 0) {
          if (!count++) {
            ++owners;
            owner_xor ^= event.net;
          }
        } else {
          require(count > 0, "Channel scene sweep count underflow");
          if (!--count) {
            --owners;
            owner_xor ^= event.net;
          }
        }
      }
      previous = x;
    }
    require(owners == 0, "Channel scene sweep left active owners");
    return row.spans;
  }
#if defined(PCBDC_VERIFY_GEOMETRY)
  void verify_row(const std::vector<OwnerSpan> &actual, uint32_t wc,
                  uint32_t layer, uint32_t y, bool via_field) {
    Row independent;
    auto rules = db.design->rules();
    for (uint32_t id = 0; id < objects.size(); ++id) {
      const auto &object = objects[id];
      if (!object.references)
        continue;
      const auto c = object.copper;
      if (!via_field && !(c.layers & (uint32_t(1) << r.layers[layer])))
        continue;
      auto gap =
          std::max(r.classes[wc].clearance,
                   db.design->nets()->Get(uint32_t(c.net))->clearance_nm());
      long double radius = (long double)((via_field ? rules->via_diameter_nm()
                                                    : r.classes[wc].width) +
                                         c.width_nm) /
                               2 +
                           gap + 2;
      if (via_field && c.drill_nm)
        radius = std::max(
            radius, (long double)(rules->via_drill_nm() + c.drill_nm) / 2 +
                        std::max(rules->hole_clearance_nm(),
                                 rules->pad_hole_clearance_nm()) +
                        2);
      if (auto extent = capsule_x(c, r.y0 + int64_t(y) * r.pitch, radius)) {
        auto lo = int32_t(std::ceil((extent->first - r.x0) / r.pitch)),
             hi = int32_t(std::floor((extent->second - r.x0) / r.pitch));
        if (lo <= hi)
          independent.entries.push_back({id, lo, hi});
      }
    }
    require(actual == refresh(independent),
            "Incremental channel occupancy disagrees with fresh "
            "active-geometry reconstruction");
  }
#endif
  const std::vector<OwnerSpan> &trace(uint32_t wc, uint32_t layer, uint32_t y) {
    ensure(wc);
    const auto &result = refresh(models[wc].trace[layer * r.ny + y]);
#if defined(PCBDC_VERIFY_GEOMETRY)
    verify_row(result, wc, layer, y, false);
#endif
    return result;
  }
  const std::vector<OwnerSpan> &via(uint32_t wc, uint32_t y) {
    ensure(wc);
    const auto &result = refresh(models[wc].via[y]);
#if defined(PCBDC_VERIFY_GEOMETRY)
    verify_row(result, wc, 0, y, true);
#endif
    return result;
  }
};
