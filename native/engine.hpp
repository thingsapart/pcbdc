// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// The engine's data model, and the declarations its four translation units share.
//
// Every translation unit includes this file: database.cpp directly; placement.cpp, global.cpp and
// router.cpp through geometry.hpp. It needs the FlatBuffers headers generated from
// schema/physical.fbs and schema/state.fbs (namespace pcbdc::ir).
//
// Two kinds of things live here. What is defined inline is the model: Database (the compiled
// board, immutable), SpatialIndex and Page (pads of 64 components, indexed), Candidate (one state
// of the board, copy-on-write) and save(). What is only declared is the interface between
// translation units: router.cpp defines the functions about copper, packages, access and the
// repair contract; global.cpp those about plans (routing_guides, plane_taps, exact_allocations,
// global_identity, global_retained_seed); placement.cpp defines placement_valid. The structs
// RouteState, GlobalState, GlobalResources, PackageStore and PackageAccessState are complete in
// one translation unit only; a Candidate holds each through a shared_ptr, and the other units
// reach them through the declared functions.
//
// Parts, in order:
//   1. Basics: limits, rotation_basis, require, coordinate checks
//   2. Hash (SHA-256) and Mapping (read-only file)
//   3. Exact integer geometry on schema polygons
//   4. Database: validation of the compiled board, pads per net, rotated pad positions
//   5. Spatial index: Bounds, SpatialIndex, Page
//   6. Routing state seen from outside router.cpp; Guide, PlaneTap, RoutePoint
//   7. Option readers shared by the planner and the router (pairs, exits, via sizes, costs)
//   8. Planner and router interface: ExactAllocation, PlanGeometry, PlanningSeed
//   9. Pieces of candidate state: DirtyState, RepairContract, package and access functions
//  10. Candidate
//  11. Saving: publish, save, report
//  12. guard, and the structs behind the C handles
#pragma once
#include "api.h"
#include "options.hpp"
#include "physical_generated.h"
#include "state_generated.h"
#include <algorithm>
#include <array>
#include <atomic>
#include <bit>
#include <chrono>
#include <cmath>
#include <cstring>
#include <fcntl.h>
#include <filesystem>
#include <iomanip>
#include <limits>
#include <memory>
#include <numbers>
#include <openssl/evp.h>
#include <optional>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

namespace pcbdc::native {
// ---- Part 1: basics ----
// Limits, the exact rotation table, and require(): every check in the engine throws through it,
// and guard() (part 12) turns the exception into an error at the C interface.
namespace ir = pcbdc::ir;
struct PackageAccessState;
constexpr int64_t coordinate_limit = 1'000'000'000'000LL;
constexpr size_t page_size = 64;
// Cardinal source angles are exact microdegrees. Preserve their exact matrix
// entries so a boundary-aligned courtyard cannot acquire a spurious crossing.
inline std::pair<long double, long double> rotation_basis(long double angle) {
  auto a = std::fmod(angle, 360'000'000.L);
  if (a < 0) a += 360'000'000.L;
  if (a == 0) return {1,0};
  if (a == 90'000'000.L) return {0,1};
  if (a == 180'000'000.L) return {-1,0};
  if (a == 270'000'000.L) return {0,-1};
  const auto radians = angle * std::numbers::pi_v<long double> / 180'000'000.L;
  return {std::cos(radians),std::sin(radians)};
}
extern thread_local std::string last_error;
extern thread_local std::string response;
struct Unsupported : std::runtime_error {
  using std::runtime_error::runtime_error;
};

inline void require(bool ok, const std::string &message) {
  if (!ok)
    throw std::runtime_error(message);
}
// Overload for literal messages: a check that passes inside a routing loop must not build a
// std::string. Messages assembled at run time use the overload above.
inline void require(bool ok, const char *message) {
  if (!ok)
    throw std::runtime_error(message);
}
inline void coordinate(int64_t value) {
  require(value >= -coordinate_limit && value <= coordinate_limit,
          "Coordinate out of range");
}
inline bool hex_digest(const flatbuffers::String *value) {
  return value && value->size() == 64 &&
         std::all_of(value->begin(), value->end(), [](char c) {
           return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
         });
}

// ---- Part 2: Hash and Mapping ----
// SHA-256 over bytes and little-endian integers (every digest and cache key in the engine), and
// a read-only memory mapping of an input file of at most 512 MB.
class Hash {
  std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> context{
      EVP_MD_CTX_new(), EVP_MD_CTX_free};

public:
  Hash() {
    require(context &&
                EVP_DigestInit_ex(context.get(), EVP_sha256(), nullptr) == 1,
            "Cannot initialize SHA-256");
  }
  void add(const void *data, size_t size) {
    require(EVP_DigestUpdate(context.get(), data, size) == 1,
            "Cannot update SHA-256");
  }
  void integer(uint64_t value, size_t bytes = 8) {
    std::array<unsigned char, 8> encoded{};
    for (size_t i = 0; i < bytes; ++i)
      encoded[i] = static_cast<unsigned char>(value >> (8 * i));
    add(encoded.data(), bytes);
  }
  std::string finish() {
    std::array<unsigned char, EVP_MAX_MD_SIZE> bytes{};
    unsigned count = 0;
    require(EVP_DigestFinal_ex(context.get(), bytes.data(), &count) == 1,
            "Cannot finish SHA-256");
    std::ostringstream out;
    out << std::hex << std::setfill('0');
    for (unsigned i = 0; i < count; ++i)
      out << std::setw(2) << static_cast<unsigned>(bytes[i]);
    return out.str();
  }
};

class Mapping {
  void *address = MAP_FAILED;

public:
  size_t size = 0;
  explicit Mapping(const char *path) {
    require(path && *path, "Empty file path");
    int fd = ::open(path, O_RDONLY | O_CLOEXEC);
    require(fd >= 0, "Cannot open input file: " + std::string(path));
    struct stat stat{};
    if (::fstat(fd, &stat) != 0 || !S_ISREG(stat.st_mode) || stat.st_size < 8 ||
        stat.st_size > 512 * 1024 * 1024) {
      ::close(fd);
      throw std::runtime_error("Input is not a bounded regular file");
    }
    size = static_cast<size_t>(stat.st_size);
    address = ::mmap(nullptr, size, PROT_READ, MAP_PRIVATE, fd, 0);
    ::close(fd);
    require(address != MAP_FAILED, "Cannot map input file");
  }
  Mapping(const Mapping &) = delete;
  ~Mapping() {
    if (address != MAP_FAILED)
      ::munmap(address, size);
  }
  const uint8_t *bytes() const { return static_cast<const uint8_t *>(address); }
  std::string digest() const {
    Hash h;
    h.add(address, size);
    return h.finish();
  }
};

// ---- Part 3: exact integer geometry on schema polygons ----
// 128-bit cross products, so outline and courtyard tests have no rounding. Used to validate the
// compiled board and placement domains; routing uses the floating-point functions of geometry.hpp.
using Wide = __int128_t;
inline Wide cross(const ir::Point &a, const ir::Point &b, const ir::Point &c) {
  return Wide(b.x() - a.x()) * (c.y() - a.y()) -
         Wide(b.y() - a.y()) * (c.x() - a.x());
}
inline bool on_segment(const ir::Point &a, const ir::Point &b,
                       const ir::Point &p) {
  return cross(a, b, p) == 0 && p.x() >= std::min(a.x(), b.x()) &&
         p.x() <= std::max(a.x(), b.x()) && p.y() >= std::min(a.y(), b.y()) &&
         p.y() <= std::max(a.y(), b.y());
}
inline int sign(Wide x) { return (x > 0) - (x < 0); }
inline bool intersects(const ir::Point &a, const ir::Point &b,
                       const ir::Point &c, const ir::Point &d) {
  return (sign(cross(a, b, c)) * sign(cross(a, b, d)) < 0 &&
          sign(cross(c, d, a)) * sign(cross(c, d, b)) < 0) ||
         on_segment(a, b, c) || on_segment(a, b, d) || on_segment(c, d, a) ||
         on_segment(c, d, b);
}
inline bool inside(const ir::Point &p, const ir::Polygon *polygon,
                   bool strict = false) {
  auto vertices = polygon->vertices();
  bool result = false;
  for (uint32_t i = 0; i < vertices->size(); ++i) {
    const auto &a = *vertices->Get(i);
    const auto &b = *vertices->Get((i + 1) % vertices->size());
    if (on_segment(a, b, p))
      return !strict;
    if ((a.y() > p.y()) != (b.y() > p.y()) &&
        (cross(a, b, p) > 0) == (b.y() > a.y()))
      result = !result;
  }
  return result;
}
inline bool polygon_edges_intersect(const ir::Polygon *a,
                                    const ir::Polygon *b) {
  auto av = a->vertices(), bv = b->vertices();
  for (uint32_t i = 0; i < av->size(); ++i)
    for (uint32_t j = 0; j < bv->size(); ++j)
      if (intersects(*av->Get(i), *av->Get((i + 1) % av->size()), *bv->Get(j),
                     *bv->Get((j + 1) % bv->size())))
        return true;
  return false;
}
inline void validate_polygon(const ir::Polygon *polygon) {
  require(polygon && polygon->vertices(), "Missing polygon");
  auto v = polygon->vertices();
  size_t n = v->size();
  require(n >= 3 && n <= 100'000, "Invalid polygon vertex count");
  std::set<std::pair<int64_t, int64_t>> unique;
  Wide area = 0;
  for (size_t i = 0; i < n; ++i) {
    const auto &a = *v->Get(static_cast<uint32_t>(i));
    const auto &b = *v->Get(static_cast<uint32_t>((i + 1) % n));
    coordinate(a.x());
    coordinate(a.y());
    require(unique.emplace(a.x(), a.y()).second, "Duplicate polygon vertex");
    area += Wide(a.x()) * b.y() - Wide(a.y()) * b.x();
  }
  require(area != 0, "Zero-area polygon");
  // The self-intersection test below is quadratic, so the vertex count is bounded.
  require(n <= 4096, "Polygon validation vertex budget exceeded");
  for (size_t i = 0; i < n; ++i)
    for (size_t j = i + 1; j < n; ++j) {
      if (j == i + 1 || (i == 0 && j == n - 1))
        continue;
      require(!intersects(*v->Get(static_cast<uint32_t>(i)),
                          *v->Get(static_cast<uint32_t>((i + 1) % n)),
                          *v->Get(static_cast<uint32_t>(j)),
                          *v->Get(static_cast<uint32_t>((j + 1) % n))),
              "Self-intersecting polygon");
    }
}

// ---- Part 4: Database ----
// The compiled board: a memory-mapped FlatBuffers file (ir::Design), validated once in the
// constructor and never changed. Besides the mapped data it holds the pads of each net
// (net_offsets, net_pads) and, per component and allowed rotation, the rotated pad positions
// (variants; components with the same footprint share one Variant).
struct Variant {
  std::vector<pcbdc_point> local;
};
struct Database {
  Mapping mapping;
  const ir::Design *design;
  std::string digest;
  std::vector<uint32_t> net_offsets, net_pads;
  std::vector<std::unordered_map<int32_t, std::shared_ptr<const Variant>>>
      variants;
  size_t variant_bytes = 0;
  explicit Database(const char *path) : mapping(path), design(nullptr) {
    flatbuffers::Verifier verifier(mapping.bytes(), mapping.size, 64,
                                   2'000'000);
    require(ir::VerifyDesignBuffer(verifier),
            "Invalid or truncated physical IR");
    design = ir::GetDesign(mapping.bytes());
    require(design->major() == 1, "Unsupported IR major version");
    require(hex_digest(design->semantic_hash()), "Invalid semantic hash");
    for (auto cap : *design->required_capabilities())
      require(cap->str() == "physical-ir-v1" ||
                  cap->str() == "physical-planes-v1" ||
                  cap->str() == "physical-interfaces-v1" ||
                  cap->str() == "physical-plane-access-v1" ||
                  cap->str() == "physical-explicit-copper-v1" ||
                  cap->str() == "physical-trunk-pours-v1",
              "Unsupported required capability: " + cap->str());
    require(!design->name()->str().empty(), "Empty design name");
    const auto nc = design->components()->size(), np = design->pads()->size(),
               nn = design->nets()->size(), nl = design->layers()->size();
    require(nc > 0 && nc <= 1'000'000 && np <= 10'000'000 && nn <= 1'000'000 &&
                nl >= 2 && nl <= 32,
            "Invalid design dimensions");
    validate_polygon(design->outline());
    require(design->cutouts()->size() <= 4096, "Cutout count budget exceeded");
    for (uint32_t i = 0; i < design->cutouts()->size(); ++i) {
      auto p = design->cutouts()->Get(i);
      validate_polygon(p);
      require(inside(*p->vertices()->Get(0), design->outline(), true) &&
                  !polygon_edges_intersect(p, design->outline()),
              "Cutout outside or touching board outline");
      for (uint32_t j = 0; j < i; ++j) {
        auto other = design->cutouts()->Get(j);
        require(!inside(*p->vertices()->Get(0), other) &&
                    !inside(*other->vertices()->Get(0), p) &&
                    !polygon_edges_intersect(p, other),
                "Overlapping cutouts");
      }
    }
    const uint32_t full_mask = nl == 32 ? UINT32_MAX : (uint32_t(1) << nl) - 1;
    std::unordered_set<std::string> names;
    for (auto layer : *design->layers()) {
      require(names.insert(layer->name()->str()).second,
              "Duplicate layer name");
      require(layer->reference_net() >= -1 &&
                  layer->reference_net() < static_cast<int32_t>(nn),
              "Invalid reference net");
      coordinate(layer->copper_thickness_nm());
      require(layer->copper_thickness_nm() > 0, "Invalid copper thickness");
      require(!(layer->routing() && layer->reference_net() >= 0),
              "Reference plane reserved from signal routing");
    }
    names.clear();
    for (auto net : *design->nets()) {
      require(names.insert(net->name()->str()).second, "Duplicate net name");
      require(net->width_nm() > 0 &&
                  net->preferred_width_nm() >= net->width_nm() &&
                  net->clearance_nm() > 0,
              "Invalid net rules");
      require(net->width_nm() >= design->rules()->track_width_nm() &&
                  net->clearance_nm() >= design->rules()->clearance_nm(),
              "Net violates fabrication floors");
      coordinate(net->width_nm());
      coordinate(net->preferred_width_nm());
      coordinate(net->clearance_nm());
      require(net->allowed_layers() && !(net->allowed_layers() & ~full_mask),
              "Invalid net layer mask");
    }
    const auto r = design->rules();
    for (auto value :
         {r->clearance_nm(), r->track_width_nm(), r->via_diameter_nm(),
          r->via_drill_nm(), r->min_hole_nm(), r->hole_clearance_nm(),
          r->pad_hole_clearance_nm(), r->annular_nm(), r->edge_nm(),
          r->zone_min_thickness_nm(), r->board_thickness_nm()}) {
      coordinate(value);
      require(value > 0, "Invalid fabrication rule");
    }
    require(r->same_net_pad_clearance_nm() >= 0,
            "Invalid same-net pad clearance");
    coordinate(r->same_net_pad_clearance_nm());
    require(r->via_diameter_nm() >= r->via_drill_nm() + 2 * r->annular_nm() &&
                r->via_drill_nm() >= r->min_hole_nm(),
            "Invalid via fabrication rule");
    for (auto asset : *design->assets()) {
      require(hex_digest(asset->sha256()), "Invalid asset digest");
      if (asset->text()) {
        Hash hash;
        hash.add(asset->text()->data(), asset->text()->size());
        require(hash.finish() == asset->sha256()->str(),
                "Embedded footprint asset hash mismatch");
      }
    }
    names.clear();
    if (auto groups = design->functional_groups()) {
      std::vector<uint8_t> owned(nc);
      for (auto group : *groups) {
        require(group->name()->size() &&
                    names.insert(group->name()->str()).second &&
                    group->components()->size(),
                "Invalid functional group name/members");
        for (auto member : *group->components()) {
          require(member < nc && !owned[member],
                  "Invalid or duplicate functional group owner");
          owned[member] = 1;
        }
      }
      require(std::all_of(owned.begin(), owned.end(),
                          [](auto v) { return v == 1; }),
              "Incomplete functional group ownership");
      names.clear();
    }
    // Declared relationships, ownership, placement groups and power trees (all optional).
    if (auto list = design->relationships()) {
      require(list->size() <= 1'000'000, "Relationship budget exceeded");
      auto endpoint = [&](const ir::Endpoint *e) {
        require(e->component() >= -1 && e->component() < static_cast<int32_t>(nc) &&
                    e->pads()->size() > 0,
                "Invalid relationship endpoint");
        for (auto p : *e->pads()) {
          require(p < np, "Invalid relationship pad");
          require(e->component() < 0 ||
                      design->pads()->Get(p)->component() == uint32_t(e->component()),
                  "Relationship pad outside its component");
        }
      };
      for (auto r : *list) {
        endpoint(r->a());
        if (r->b())
          endpoint(r->b());
        require(std::isfinite(r->weight()) && r->weight() >= 0 &&
                    r->target_nm() >= -1 && r->target_nm() <= coordinate_limit,
                "Invalid relationship weight/target");
      }
    }
    if (auto list = design->ownership())
      for (auto o : *list)
        require(o->member() < nc && o->owner() < nc && o->member() != o->owner(),
                "Invalid ownership");
    if (auto list = design->placement_groups())
      for (auto g : *list) {
        require(g->components()->size() > 0, "Empty placement group");
        for (auto m : *g->components())
          require(m < nc, "Invalid placement group member");
      }
    if (auto list = design->power_trees())
      for (auto t : *list) {
        require(t->nodes()->size() > 0 && std::isfinite(t->ambient_c()) &&
                    std::isfinite(t->max_c()) && t->max_c() >= t->ambient_c(),
                "Invalid power tree");
        for (uint32_t k = 0; k < t->nodes()->size(); ++k) {
          auto n = t->nodes()->Get(k);
          require(n->pad() < np && n->parent() >= -1 &&
                      n->parent() < static_cast<int32_t>(k) &&
                      std::isfinite(n->peak_a()) && n->peak_a() >= 0 &&
                      std::isfinite(n->limit_v()) && (n->limit_v() == -1 || n->limit_v() > 0),
                  "Invalid power node (parents must precede children)");
        }
      }
    if (auto interfaces = design->interfaces()) {
      require(interfaces->size() <= 4096, "Interface budget exceeded");
      for (auto interface : *interfaces) {
        require(interface->name()->size() &&
                    names.insert(interface->name()->str()).second &&
                    interface->source() < nc && interface->destination() < nc &&
                    interface->source() != interface->destination() &&
                    interface->nets()->size(),
                "Invalid interface endpoints/name");
        std::unordered_set<uint32_t> members;
        for (auto net : *interface->nets()) {
          require(net < nn && members.insert(net).second,
                  "Invalid or duplicate interface member");
          for (auto component : {interface->source(), interface->destination()})
            require(std::any_of(design->pads()->begin(), design->pads()->end(),
                                [&](auto p) {
                                  return p->component() == component &&
                                         p->net() == int32_t(net);
                                }),
                    "Interface terminal missing from endpoint");
        }
      }
      names.clear();
    }
    uint32_t next_pad = 0;
    // Check every pad coordinate before computing rotated positions.
    for (auto p : *design->pads()) {
      require(p->component() < nc && p->local() && p->size() && p->drill() &&
                  p->drill_offset() && p->copper_offset(),
              "Missing/invalid pad geometry");
      for (auto pt : {p->local(), p->size(), p->drill(), p->drill_offset(),
                      p->copper_offset()}) {
        coordinate(pt->x());
        coordinate(pt->y());
      }
    }
    variants.resize(nc);
    std::unordered_map<std::string, std::shared_ptr<const Variant>> shared;
    for (uint32_t i = 0; i < nc; ++i) {
      auto c = design->components()->Get(i);
      require(names.insert(c->reference()->str()).second,
              "Duplicate component reference");
      require(c->asset() < design->assets()->size() &&
                  design->assets()->Get(c->asset())->text(),
              "Invalid footprint asset index");
      require(c->first_pad() == next_pad && c->pad_count() <= np - next_pad,
              "Noncontiguous component pad range");
      next_pad += c->pad_count();
      require(c->pose() && c->domain()->points()->size() > 0 &&
                  c->domain()->rotations_udeg()->size() > 0,
              "Missing pose/domain");
      coordinate(c->pose()->x());
      coordinate(c->pose()->y());
      const auto d = c->domain();
      require(d->rotations_udeg()->size() <= 4096,
              "Orientation domain budget exceeded");
      require(d->kind() >= ir::DomainKind::Fixed &&
                  d->kind() <= ir::DomainKind::Edge,
              "Unknown placement domain");
      require(d->anchor() >= -1 && d->anchor() < static_cast<int32_t>(nc) &&
                  d->anchor() != static_cast<int32_t>(i),
              "Invalid placement anchor");
      for (auto p : *d->points()) {
        coordinate(p->x());
        coordinate(p->y());
      }
      if (d->kind() == ir::DomainKind::Region)
        require(d->points()->size() == 2, "Region needs two bounds");
      if (d->kind() == ir::DomainKind::Fixed)
        require(d->points()->size() == 1, "Fixed pose needs one position");
      for (auto polygon : *c->courtyard())
        validate_polygon(polygon);
      Hash local_hash;
      for (uint32_t p = c->first_pad(); p < c->first_pad() + c->pad_count();
           ++p) {
        auto pad = design->pads()->Get(p);
        local_hash.integer(static_cast<uint64_t>(pad->local()->x()));
        local_hash.integer(static_cast<uint64_t>(pad->local()->y()));
      }
      const auto local_digest = local_hash.finish();
      for (auto a : *d->rotations_udeg()) {
        require(a >= 0 && a < 360'000'000, "Invalid orientation");
        std::string key = local_digest + ":" + std::to_string(a) + ":" +
                          std::to_string(c->pose()->bottom());
        auto found = shared.find(key);
        if (found == shared.end()) {
          auto variant = std::make_shared<Variant>();
          variant->local.reserve(c->pad_count());
          // Positive KiCad angles are counterclockwise on a Y-down board.
          const auto [cs, sn] = rotation_basis(a);
          for (uint32_t p = c->first_pad(); p < c->first_pad() + c->pad_count();
               ++p) {
            auto pad = design->pads()->Get(p);
            require(pad->local(), "Missing pad position");
            // KiCad's bottom-side angle convention mirrors local Y
            // before rotation, regardless of the interactive flip axis.
            const double x = double(pad->local()->x()),
                         y = double(pad->local()->y()) *
                             (c->pose()->bottom() ? -1 : 1);
            variant->local.push_back({std::llround(cs * x + sn * y),
                                      std::llround(-sn * x + cs * y)});
          }
          variant_bytes += variant->local.size() * sizeof(pcbdc_point);
          require(variant_bytes <= 128 * 1024 * 1024,
                  "Orientation geometry cache budget exceeded");
          found = shared.emplace(key, variant).first;
        }
        require(found->second->local.size() == c->pad_count(),
                "Inconsistent shared footprint pad count");
        variants[i].emplace(a, found->second);
      }
      require(variants[i].contains(c->pose()->angle_udeg()),
              "Initial pose not in orientation domain");
    }
    require(next_pad == np, "Orphan pads outside component ranges");
    names.clear();
    net_offsets.assign(nn + 1, 0);
    for (uint32_t i = 0; i < np; ++i) {
      auto p = design->pads()->Get(i);
      require(names.insert(p->identity()->str()).second,
              "Duplicate physical pad identity");
      require(p->component() < nc, "Invalid pad owner");
      auto c = design->components()->Get(p->component());
      require(i >= c->first_pad() && i < c->first_pad() + c->pad_count(),
              "Pad owner/range mismatch");
      require(p->net() >= -1 && p->net() < static_cast<int32_t>(nn),
              "Invalid pad net");
      require(p->local() && p->size() && p->drill() && p->drill_offset() &&
                  p->copper_offset(),
              "Missing pad geometry");
      for (auto pt : {p->local(), p->size(), p->drill(), p->drill_offset(),
                      p->copper_offset()}) {
        coordinate(pt->x());
        coordinate(pt->y());
      }
      require(p->size()->x() > 0 && p->size()->y() > 0 &&
                  p->drill()->x() >= 0 && p->drill()->y() >= 0,
              "Invalid pad size/drill");
      require(!(p->copper_layers() & ~full_mask), "Invalid pad layer mask");
      require(p->shape() >= ir::PadShape::Rect &&
                  p->shape() <= ir::PadShape::ChamferedRect,
              "Unknown pad shape");
      require(p->kind() >= ir::PadType::Smd &&
                  p->kind() <= ir::PadType::Connect,
              "Unknown pad type");
      require(std::isfinite(p->roundrect_ratio()) &&
                  p->roundrect_ratio() >= 0 && p->roundrect_ratio() <= .5,
              "Invalid rounded pad ratio");
      if (p->net() >= 0)
        ++net_offsets[static_cast<size_t>(p->net()) + 1];
    }
    for (size_t i = 1; i < net_offsets.size(); ++i)
      net_offsets[i] += net_offsets[i - 1];
    net_pads.resize(net_offsets.back());
    auto cursor = net_offsets;
    for (uint32_t i = 0; i < np; ++i) {
      auto p = design->pads()->Get(i);
      if (p->net() >= 0)
        net_pads[cursor[static_cast<size_t>(p->net())]++] = i;
    }
    for (auto ex : *design->exclusions()) {
      validate_polygon(ex->polygon());
      require(ex->anchor() >= -1 && ex->anchor() < static_cast<int32_t>(nc),
              "Invalid exclusion anchor");
      require(!(ex->layer_mask() & ~full_mask), "Invalid exclusion layer mask");
      if (ex->nets())
        for (auto net : *ex->nets())
          require(net < design->nets()->size(), "Invalid exclusion net");
    }
    if (design->planes()) {
      require(design->planes()->size() <= 1024, "Plane count budget exceeded");
      std::unordered_set<std::string> plane_names;
      for (auto plane : *design->planes()) {
        require(!plane->name()->str().empty() &&
                    plane_names.insert(plane->name()->str()).second,
                "Duplicate or empty plane identity");
        require(plane->net() < nn && plane->layer() < nl,
                "Invalid plane net/layer");
        if (plane->prefer_access_vias()) {
          bool other = false;
          for (auto q : *design->planes())
            other |= q->net() == plane->net() && q->layer() != plane->layer();
          require(other, "Plane access-via preference requires another same-net plane layer");
        }
        validate_polygon(plane->outline());
        require(plane->holes()->size() <= 4096, "Plane hole budget exceeded");
        for (uint32_t i = 0; i < plane->holes()->size(); ++i) {
          auto hole = plane->holes()->Get(i);
          validate_polygon(hole);
          require(inside(*hole->vertices()->Get(0), plane->outline(), true) &&
                      !polygon_edges_intersect(hole, plane->outline()),
                  "Plane hole outside/touching region");
          for (uint32_t j = 0; j < i; ++j) {
            auto other = plane->holes()->Get(j);
            require(!inside(*hole->vertices()->Get(0), other) &&
                        !inside(*other->vertices()->Get(0), hole) &&
                        !polygon_edges_intersect(hole, other),
                    "Overlapping plane holes");
          }
        }
        require(
            plane->clearance_nm() >=
                    std::max(
                        r->clearance_nm(),
                        design->nets()->Get(plane->net())->clearance_nm()) &&
                plane->min_thickness_nm() >= r->zone_min_thickness_nm() &&
                plane->thermal_gap_nm() >= r->clearance_nm() &&
                plane->thermal_spoke_width_nm() >=
                    std::max(r->track_width_nm(), plane->min_thickness_nm()),
            "Plane rules violate fabrication/net floors");
        for (auto value :
             {plane->clearance_nm(), plane->min_thickness_nm(),
              plane->thermal_gap_nm(), plane->thermal_spoke_width_nm()})
          coordinate(value);
        require(!plane->reserve_layer() ||
                    !design->layers()->Get(plane->layer())->routing(),
                "Reserved plane layer permits signal routing");
        require(plane->requires_fill_verification(),
                "Plane connectivity cannot bypass fill verification");
      }
    }
    digest = mapping.digest();
    ++pcbdc::design_generation(); // caches built for an earlier design at this address are stale now
  }
  ~Database() { ++pcbdc::design_generation(); }
  Database(const Database &) = delete;
  Database &operator=(const Database &) = delete;
};

// ---- Part 5: spatial index ----
// Pads are indexed per Page of 64 components: a small bounding-box tree over the pads' copper,
// plus per pad the numbers the clearance tests need (PreparedPad). A page's index is built on
// first use and dropped when one of its components moves.
struct Bounds {
  int64_t x1 = std::numeric_limits<int64_t>::max(), y1 = x1;
  int64_t x2 = std::numeric_limits<int64_t>::min(), y2 = x2;
  bool meets(const Bounds &b) const {
    return x1 <= b.x2 && b.x1 <= x2 && y1 <= b.y2 && b.y1 <= y2;
  }
  void merge(const Bounds &b) {
    x1 = std::min(x1, b.x1);
    y1 = std::min(y1, b.y1);
    x2 = std::max(x2, b.x2);
    y2 = std::max(y2, b.y2);
  }
};
struct Entry {
  Bounds bounds;
  uint32_t pad, layers;
};
struct Node {
  Bounds bounds;
  uint32_t first = 0, count = 0, left = 0, right = 0;
};
struct SpatialIndex {
  struct PreparedPad {
    long double x, y, cs, sn, hx, hy, corner;
    long double drill_x, drill_y, drill_hx, drill_hy, drill_radius;
    int32_t net;
    uint32_t layers;
    bool smd, nonplated, supported;
    bool via_in_pad;
  };
  uint32_t first_pad = 0;
  std::vector<PreparedPad> prepared;
  std::vector<Entry> entries;
  std::vector<Node> nodes;
  uint32_t build(uint32_t first, uint32_t count) {
    const auto index = static_cast<uint32_t>(nodes.size());
    nodes.emplace_back();
    Bounds bounds;
    for (auto i = first; i < first + count; ++i)
      bounds.merge(entries[i].bounds);
    nodes[index].bounds = bounds;
    if (count <= 8) {
      nodes[index].first = first;
      nodes[index].count = count;
      return index;
    }
    const bool x_axis = bounds.x2 - bounds.x1 > bounds.y2 - bounds.y1;
    const auto middle = first + count / 2;
    std::nth_element(entries.begin() + first, entries.begin() + middle,
                     entries.begin() + first + count,
                     [x_axis](const Entry &a, const Entry &b) {
                       const auto ac = x_axis ? a.bounds.x1 + a.bounds.x2
                                              : a.bounds.y1 + a.bounds.y2;
                       const auto bc = x_axis ? b.bounds.x1 + b.bounds.x2
                                              : b.bounds.y1 + b.bounds.y2;
                       return ac == bc ? a.pad < b.pad : ac < bc;
                     });
    const auto left = build(first, middle - first),
               right = build(middle, first + count - middle);
    nodes[index].left = left;
    nodes[index].right = right;
    return index;
  }
  size_t query(const Bounds &area, uint32_t layers, uint32_t *output) const {
    if (nodes.empty())
      return 0;
    std::array<uint32_t, 64> stack{};
    size_t work = 1, count = 0;
    while (work) {
      const auto &node = nodes[stack[--work]];
      if (!node.bounds.meets(area))
        continue;
      if (node.count) {
        for (auto i = node.first; i < node.first + node.count; ++i) {
          const auto &e = entries[i];
          if ((e.layers & layers) && e.bounds.meets(area))
            output[count++] = e.pad;
        }
      } else {
        require(work + 2 <= stack.size(),
                "Spatial traversal depth budget exceeded");
        stack[work++] = node.left;
        stack[work++] = node.right;
      }
    }
    return count;
  }
};
// The std::atomic_* overloads for shared_ptr are deprecated in C++20 and newer GCC warns about them, but libc++
// has no std::atomic<std::shared_ptr>. Every page index access goes through these, with the warning silenced here.
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wdeprecated-declarations"
using SpatialPtr = std::shared_ptr<const SpatialIndex>;
inline SpatialPtr load_spatial(const SpatialPtr *at) { return std::atomic_load(at); }
inline void store_spatial(SpatialPtr *at, SpatialPtr value) {
  std::atomic_store(at, std::move(value));
}
inline bool exchange_spatial(SpatialPtr *at, SpatialPtr *expected,
                             SpatialPtr value) {
  return std::atomic_compare_exchange_strong(at, expected, std::move(value));
}
#pragma GCC diagnostic pop
struct Page {
  std::array<pcbdc_pose, page_size> poses{};
  mutable std::shared_ptr<const SpatialIndex> spatial;
  Page() = default;
  Page(const Page &other)
      : poses(other.poses), spatial(load_spatial(&other.spatial)) {}
};
// ---- Part 6: routing state seen from outside router.cpp ----
// RouteState (copper, its index, the connectivity audit) is defined in router.cpp. Placement and
// global planning read it through these functions.
struct RouteState;
struct Candidate;
bool placement_valid(const Candidate &);
void routing_hash(Hash &, const std::shared_ptr<const RouteState> &);
void physical_routing_hash(Hash &, const std::shared_ptr<const RouteState> &);
bool has_routing_geometry(const std::shared_ptr<const RouteState> &);
// The candidate's copper, for code that cannot see RouteState.
const std::vector<pcbdc_copper> &routing_copper(const Candidate &);
// Copper exists and was routed at the current placement.
bool routing_current(const Candidate &);
bool routing_plane_access(const Candidate &, uint32_t pad);
// Component id of every pad, then of every copper object, from the contact audit; nullptr when
// the copper has no verified audit.
const std::vector<uint32_t> *routing_components(const Candidate &);
// Nets whose copper the last eviction rip-up removed (empty otherwise).
std::vector<uint32_t> routing_invalidated_nets(const Candidate &);
struct RoutingTables {
  flatbuffers::Offset<flatbuffers::Vector<flatbuffers::Offset<ir::Copper>>>
      copper;
  flatbuffers::Offset<flatbuffers::Vector<uint32_t>> connected, roots,
      attempted;
  flatbuffers::Offset<flatbuffers::String> poses, state_digest;
  std::optional<ir::RouteContext> context;
  flatbuffers::Offset<flatbuffers::String> evaluator_key;
  uint32_t flags = 0;
  flatbuffers::Offset<flatbuffers::String> evaluation_key;
  flatbuffers::Offset<ir::EvaluationMeta> meta;
};
RoutingTables save_routing(flatbuffers::FlatBufferBuilder &, const Candidate &);
void restore_routing(Candidate &, const ir::CandidateState *);
struct GlobalResources;
struct GlobalState;
// A guide is one rectangle (or via site) of a global plan on one layer; a plane tap is the place
// where a pad of a plane net reaches its plane; a route point is a position on a layer.
struct Guide {
  uint32_t net, layer;
  int64_t x1, y1, x2, y2;
  bool via, conflict;
};
struct PlaneTap {
  uint32_t net, pad, plane;
  int64_t x = 0, y = 0;
  bool direct = false, planned = false;
};
struct RoutePoint {
  pcbdc_point point;
  uint32_t layer;
};
inline std::vector<RoutePoint>
compact_path(const std::vector<RoutePoint> &path) {
  std::vector<RoutePoint> result;
  for (auto p : path) {
    if (!result.empty() && result.back().layer == p.layer &&
        result.back().point.x == p.point.x &&
        result.back().point.y == p.point.y)
      continue;
    while (result.size() >= 2 && result.back().layer == p.layer &&
           result[result.size() - 2].layer == p.layer) {
      auto a = result[result.size() - 2].point, b = result.back().point;
      auto dx = Wide(b.x - a.x), dy = Wide(b.y - a.y),
           ex = Wide(p.point.x - b.x), ey = Wide(p.point.y - b.y);
      if (dx * ey - dy * ex != 0 || dx * ex + dy * ey < 0)
        break;
      result.pop_back();
    }
    result.push_back(p);
  }
  return result;
}
// ---- Part 7: option readers shared by the planner and the router ----
// Each function reads one engine option on every call, because the Python flow changes these
// between native calls.
//
// Option PAIR_DEFER: comma-separated net names the planner and the router leave alone in this call
// (the second net of each differential pair, until its partner's wide trace has been split).
inline bool pair_deferred(const std::string &name) {
  const char *value = pcbdc::option("PAIR_DEFER");
  if (!value || !*value)
    return false;
  const std::string list = "," + std::string(value) + ",";
  return list.find("," + name + ",") != std::string::npos;
}
// First net of a declared pair (option PAIRS = "A|B|w|g;..."): planned and routed as one trace of
// width 2w+g, which the polish pass later splits into the two tracks.
inline bool pair_fat(const std::string &name) {
  const char *value = pcbdc::option("PAIRS");
  if (!value || !*value)
    return false;
  const std::string list = ";" + std::string(value);
  return list.find(";" + name + "|") != std::string::npos;
}
// Second net of a split pair while its ends are being joined (option PAIR_BRIDGE: comma-separated names): its
// track from the split is not connected to anything yet, and its pads must reach each other through it.
inline bool pair_bridged(const std::string &name) {
  const char *value = pcbdc::option("PAIR_BRIDGE");
  if (!value || !*value)
    return false;
  const std::string list = "," + std::string(value) + ",";
  return list.find("," + name + ",") != std::string::npos;
}
// Declared exit of a net from a cell's authored copper (option NET_EXIT = "net|x_nm|y_nm;...", component layer): in a
// restricted pass the rest of the net attaches there and nowhere else on that copper. Without it the net may leave
// the cell from the middle of its copper and leave a part of the cell hanging on a stub.
inline bool net_exit(const std::string &name, int64_t &x, int64_t &y) {
  const char *value = pcbdc::option("NET_EXIT");
  if (!value || !*value)
    return false;
  const std::string list = ";" + std::string(value) + ";";
  const auto at = list.find(";" + name + "|");
  if (at == std::string::npos)
    return false;
  const auto a = at + name.size() + 2, bar = list.find('|', a), stop = list.find(';', a);
  if (bar == std::string::npos || bar > stop)
    return false;
  x = std::atoll(list.substr(a, bar - a).c_str());
  y = std::atoll(list.substr(bar + 1, stop - bar - 1).c_str());
  return true;
}
// Per-net via size (option NET_VIAS = "net|diameter_nm|drill_nm;..."), chosen by the Python flow from the board's
// via current table and each net's peak current. Nets not listed use the board rules' via.
template <class Design> inline std::pair<int64_t, int64_t> net_via(const Design *design, uint32_t net) {
  static thread_local std::string seen = "\x01";
  static thread_local const void *owner = nullptr;
  static thread_local uint64_t generation = UINT64_MAX;
  static thread_local std::vector<std::pair<int64_t, int64_t>> table;
  const char *value = pcbdc::option("NET_VIAS");
  const uint64_t now = pcbdc::design_generation().load();
  if (owner != design || generation != now || seen != (value ? value : "")) {
    owner = design;
    generation = now;
    seen = value ? value : "";
    table.assign(design->nets()->size(), {design->rules()->via_diameter_nm(), design->rules()->via_drill_nm()});
    size_t from = 0;
    while (from < seen.size()) {
      const auto stop = seen.find(';', from);
      const auto item = seen.substr(from, stop == std::string::npos ? std::string::npos : stop - from);
      from = stop == std::string::npos ? seen.size() : stop + 1;
      const auto a = item.find('|'), b = item.find('|', a == std::string::npos ? 0 : a + 1);
      if (a == std::string::npos || b == std::string::npos)
        continue;
      const auto name = item.substr(0, a);
      const int64_t diameter = std::atoll(item.substr(a + 1, b - a - 1).c_str()), drill = std::atoll(item.substr(b + 1).c_str());
      if (diameter <= drill || drill <= 0)
        continue;
      for (uint32_t n = 0; n < table.size(); ++n)
        if (design->nets()->Get(n)->name()->str() == name)
          table[n] = {std::max(diameter, table[n].first), std::max(drill, table[n].second)};
    }
  }
  return table[net];
}
// Per-net layer preference (option NET_LAYER_COST = "net|layer_index|pct;..."): a track step of this net on that
// layer costs pct % of its length. 100 is the preferred layer; lower values are raised to 100 so the search
// heuristic stays admissible. Nets and layers not listed cost 100 %. Set by the Python flow for the nets of a
// board's pair and plane-reference requirements, so they run on the layer next to the reference plane.
using LayerScale = std::array<double, 32>;
// Guarded areas (option AREA_COST = "layer_index|x1|y1|x2|y2|pct|net;...", nm): a track step on that layer inside the
// rectangle costs pct % of its length for every net except the named one. Set by the Python flow for planes declared
// with route_cost_pct (a non-reserving reference patch that other nets' tracks would cut). A cost, not a keep-out:
// a net with no other way still crosses.
struct CostArea { uint32_t layer; int64_t x1, y1, x2, y2; double scale; std::string net; uint32_t exempt; };
template <class Design> inline const std::vector<CostArea> &cost_areas(const Design *design) {
  static thread_local std::string seen = "\x01";
  static thread_local const void *owner = nullptr;
  static thread_local uint64_t generation = UINT64_MAX;
  static thread_local std::vector<CostArea> areas;
  const char *value = pcbdc::option("AREA_COST");
  const uint64_t now = pcbdc::design_generation().load();
  if (owner != design || generation != now || seen != (value ? value : "")) {
    owner = design;
    generation = now;
    seen = value ? value : "";
    areas.clear();
    size_t from = 0;
    while (from < seen.size()) {
      const auto stop = seen.find(';', from);
      const auto item = seen.substr(from, stop == std::string::npos ? std::string::npos : stop - from);
      from = stop == std::string::npos ? seen.size() : stop + 1;
      std::vector<std::string> f;
      size_t at = 0;
      while (true) {
        const auto bar = item.find('|', at);
        f.push_back(item.substr(at, bar == std::string::npos ? std::string::npos : bar - at));
        if (bar == std::string::npos)
          break;
        at = bar + 1;
      }
      if (f.size() != 7)
        continue;
      CostArea a{uint32_t(std::atoi(f[0].c_str())), std::atoll(f[1].c_str()), std::atoll(f[2].c_str()), std::atoll(f[3].c_str()),
                 std::atoll(f[4].c_str()), double(std::clamp(std::atoi(f[5].c_str()), 100, 2000)) / 100.0, f[6], UINT32_MAX};
      if (a.layer >= 32 || a.scale <= 1.0 || a.x1 >= a.x2 || a.y1 >= a.y2)
        continue;
      for (uint32_t n = 0; n < design->nets()->size(); ++n)
        if (design->nets()->Get(n)->name()->str() == a.net)
          a.exempt = n;
      areas.push_back(a);
    }
  }
  return areas;
}
// Cost factor (>= 1) of a track step of net at (x, y) on layer.
inline double area_scale(const std::vector<CostArea> &areas, uint32_t net, uint32_t layer, int64_t x, int64_t y) {
  double scale = 1.0;
  for (const auto &a : areas)
    if (a.layer == layer && a.exempt != net && x >= a.x1 && x <= a.x2 && y >= a.y1 && y <= a.y2)
      scale = std::max(scale, a.scale);
  return scale;
}
template <class Design> inline const LayerScale &net_layer_scales(const Design *design, uint32_t net) {
  static thread_local std::string seen = "\x01";
  static thread_local const void *owner = nullptr;
  static thread_local uint64_t generation = UINT64_MAX;
  static thread_local std::vector<LayerScale> table;
  static thread_local LayerScale unit = [] { LayerScale u; u.fill(1.0); return u; }();
  const char *value = pcbdc::option("NET_LAYER_COST");
  const uint64_t now = pcbdc::design_generation().load();
  if (owner != design || generation != now || seen != (value ? value : "")) {
    owner = design;
    generation = now;
    seen = value ? value : "";
    table.clear();
    size_t from = 0;
    while (from < seen.size()) {
      const auto stop = seen.find(';', from);
      const auto item = seen.substr(from, stop == std::string::npos ? std::string::npos : stop - from);
      from = stop == std::string::npos ? seen.size() : stop + 1;
      const auto a = item.find('|'), b = item.find('|', a == std::string::npos ? 0 : a + 1);
      if (a == std::string::npos || b == std::string::npos)
        continue;
      const auto name = item.substr(0, a);
      const int layer = std::atoi(item.substr(a + 1, b - a - 1).c_str()), pct = std::atoi(item.substr(b + 1).c_str());
      if (layer < 0 || layer >= 32 || pct <= 100)
        continue;
      for (uint32_t n = 0; n < design->nets()->size(); ++n)
        if (design->nets()->Get(n)->name()->str() == name) {
          if (table.empty())
            table.assign(design->nets()->size(), unit);
          table[n][size_t(layer)] = double(std::min(pct, 2000)) / 100.0;
        }
    }
  }
  return net < table.size() ? table[net] : unit;
}
// Option ROUTE_ONLY: when set, only the listed nets are routed in this call.
inline bool route_excluded(const std::string &name) {
  const char *value = pcbdc::option("ROUTE_ONLY");
  if (!value || !*value)
    return false;
  const std::string list = "," + std::string(value) + ",";
  return list.find("," + name + ",") == std::string::npos;
}
// ---- Part 8: planner and router interface ----
// An exact allocation is one planned connection (pad a to pad b of a net, or a plane tap with
// b = UINT32_MAX) as a complete centreline that the router lays as it stands, after checking it.
struct ExactAllocation {
  uint32_t task, net, a, b;
  std::vector<RoutePoint> path;
  // For a power net planned at its preferred width: the trunk width of this connection and one
  // flag per path point. A segment with a flagged end is laid at the net's minimum width (the
  // necks at pads, and places where the plan had to narrow). Zero trunk width means the whole
  // connection uses the minimum width.
  int64_t trunk_nm = 0;
  std::vector<uint8_t> narrow;
  ExactAllocation() = default;
  ExactAllocation(uint32_t task_, uint32_t net_, uint32_t a_, uint32_t b_, std::vector<RoutePoint> path_)
      : task(task_), net(net_), a(a_), b(b_), path(std::move(path_)) {}
};
// The router's exact geometry tests, offered to the coordinated planner (implemented by
// ExactPlanGeometry in router.cpp). ports() lists ways out of a pad on a layer; they are
// alternatives to choose from, not proof of a connection. legal() tests a set of copper against
// the board, overlay() replaces the copper of the planner's other selections, and
// occupancy_legal() tests one piece against that overlay. A plan passes all tests again as a
// whole before the router lays it.
struct PlanGeometry {
  virtual ~PlanGeometry() = default;
  virtual std::vector<std::vector<RoutePoint>> ports(uint32_t pad,
                                                     uint32_t layer) = 0;
  virtual bool legal(const std::vector<pcbdc_copper> &) = 0;
  virtual void overlay(const std::vector<pcbdc_copper> &) = 0;
  virtual bool occupancy_legal(const pcbdc_copper &) = 0;
};
struct PlanGeometryStop {};
std::unique_ptr<PlanGeometry> plan_geometry(const Candidate &, double seconds,
                                            int64_t grid,
                                            bool retain_copper = false);
// What a planner needs to know about copper that stays: the groups of pads it already connects,
// which pads reach their plane, and the copper itself (tree_copper: pieces attached to a pad).
struct PlanningSeed {
  struct TreeCopper {
    uint32_t pad;
    pcbdc_copper copper;
  };
  std::string physical_digest;
  std::vector<std::vector<uint32_t>> groups;
  std::vector<uint8_t> plane_access;
  std::vector<TreeCopper> tree_copper;
  std::vector<pcbdc_copper> copper;
};
PlanningSeed planning_seed(const Candidate &);
std::string global_retained_seed(const Candidate &);
bool copper_conflict(const Database &, const pcbdc_copper &, const pcbdc_copper &);
const std::vector<ExactAllocation> &exact_allocations(const Candidate &);
// The stored global plan, for the router: guides, plane taps and a digest of the whole plan.
const std::vector<Guide> &routing_guides(const Candidate &);
const std::vector<PlaneTap> &plane_taps(const Candidate &);
std::string global_identity(const Candidate &);
// ---- Part 9: pieces of candidate state ----
// DirtyState: components moved since the copper was routed, with the area each one left and the
// area it entered, so that the next evaluation re-routes only the nets that are affected.
struct DirtyRegion {
  uint32_t component;
  Bounds before, after;
};
struct DirtyState {
  std::string base_pose_digest;
  std::vector<DirtyRegion> regions;
};
// The pad groups an external checker found connected on an exported board (see
// pcbdc_set_repair_contract), tied to the candidate state and the board file they were checked on.
struct RepairContract {
  std::string source_physical_digest, board_sha256, pose_digest, digest;
  std::vector<std::vector<uint32_t>> groups;
  std::vector<pcbdc_copper> plane_copper;
};
flatbuffers::Offset<ir::RepairContract>
save_repair_contract(flatbuffers::FlatBufferBuilder &, const Candidate &);
void restore_repair_contract(Candidate &, const ir::RepairContract *);
// Package ownership (packages.hpp) and package access (package_access.hpp), both part of
// router.cpp: saving, restoring, reports, and the hooks that keep them valid when copper changes.
struct PackageStore;
flatbuffers::Offset<ir::PackageStore>
save_packages(flatbuffers::FlatBufferBuilder &, const Candidate &);
void restore_packages(Candidate &, const ir::PackageStore *);
std::string package_report(const Candidate &);
std::string package_routing_identity(const Candidate &);
void package_routing_change(Candidate &, const std::shared_ptr<const RouteState> &);
flatbuffers::Offset<ir::AccessStore>
save_access(flatbuffers::FlatBufferBuilder &, const Candidate &);
void restore_access(Candidate &, const ir::AccessStore *);
void access_validate(const Candidate &);
void access_routing_change(Candidate &);
std::string access_identity(const Candidate &);
std::string access_report(const Candidate &);
// The ways out of a pad that already exist as copper, for a planner that works around existing
// copper: it attaches to them instead of proposing new escapes.
std::vector<std::vector<RoutePoint>> existing_access_ports(
    const Candidate &, uint32_t pad, uint32_t layer);
std::vector<pcbdc_copper> protected_access_copper(const Candidate &);
// ---- Part 10: Candidate ----
// One state of the board. Poses are stored in pages of 64 components; every other piece of
// state is an immutable object behind a shared_ptr. Copying a candidate copies pointers only.
// set() clones the one page it writes to when that page is shared; routing, planning and the
// package calls build a new state object and swap the pointer. A copy is therefore a cheap
// snapshot, and "roll back" means keeping the old copy.
struct Candidate {
  std::shared_ptr<const PackageAccessState> access;
  std::shared_ptr<const PackageStore> packages;
  std::shared_ptr<const RepairContract> repair_contract;
  std::shared_ptr<DirtyState> dirty;
  std::shared_ptr<const GlobalResources> global_resources;
  std::shared_ptr<const struct ChannelResources> channel_resources;
  std::shared_ptr<const GlobalState> global_plan;
  std::shared_ptr<const RouteState> routing;
  std::shared_ptr<const Database> db;
  std::vector<std::shared_ptr<Page>> pages;
  size_t copied_pages = 0;
  explicit Candidate(std::shared_ptr<const Database> database)
      : db(std::move(database)) {
    const size_t n = db->design->components()->size();
    pages.reserve((n + page_size - 1) / page_size);
    for (size_t i = 0; i < n; ++i) {
      if (i % page_size == 0)
        pages.push_back(std::make_shared<Page>());
      const auto p =
          db->design->components()->Get(static_cast<uint32_t>(i))->pose();
      pages.back()->poses[i % page_size] = {p->x(),
                                            p->y(),
                                            p->angle_udeg(),
                                            static_cast<uint8_t>(p->bottom()),
                                            {0, 0, 0}};
    }
  }
  const pcbdc_pose &pose(size_t i) const {
    return pages.at(i / page_size)->poses[i % page_size];
  }
  pcbdc_point pad(size_t i) const {
    auto p = db->design->pads()->Get(static_cast<uint32_t>(i));
    auto c = db->design->components()->Get(p->component());
    const auto &at = pose(p->component());
    const auto &local = db->variants[p->component()]
                            .at(at.angle_udeg)
                            ->local[i - c->first_pad()];
    return {at.x + local.x, at.y + local.y};
  }
  std::shared_ptr<const SpatialIndex> spatial(size_t page) const {
    auto cached = load_spatial(&pages[page]->spatial);
    if (cached)
      return cached;
    auto index = std::make_shared<SpatialIndex>();
    index->first_pad = db->design->components()
                           ->Get(static_cast<uint32_t>(page * page_size))
                           ->first_pad();
    const auto end = std::min((page + 1) * page_size,
                              size_t(db->design->components()->size()));
    for (size_t component = page * page_size; component < end; ++component) {
      auto c = db->design->components()->Get(static_cast<uint32_t>(component));
      const auto &at = pose(component);
      for (uint32_t i = c->first_pad(); i < c->first_pad() + c->pad_count();
           ++i) {
        auto p = db->design->pads()->Get(i);
        const auto origin = pad(i);
        const auto a =
            int64_t(at.angle_udeg) +
            (at.bottom ? -int64_t(p->angle_udeg()) : int64_t(p->angle_udeg()));
        const auto [cs, sn] = rotation_basis(a);
        const long double ox = p->copper_offset()->x(),
                          oy = p->copper_offset()->y() * (at.bottom ? -1 : 1);
        const auto x = origin.x + std::llround(cs * ox + sn * oy),
                   y = origin.y + std::llround(-sn * ox + cs * oy);
        const auto dx =
            static_cast<int64_t>(std::ceil((std::abs(cs) * p->size()->x() +
                                            std::abs(sn) * p->size()->y()) /
                                           2)) +
            2;
        const auto dy =
            static_cast<int64_t>(std::ceil((std::abs(sn) * p->size()->x() +
                                            std::abs(cs) * p->size()->y()) /
                                           2)) +
            2;
        const auto ddx = p->drill_offset()->x(),
                   ddy = p->drill_offset()->y() * (at.bottom ? -1 : 1);
        const auto drill_x = origin.x + cs * ddx + sn * ddy,
                   drill_y = origin.y - sn * ddx + cs * ddy;
        const auto drill_dx = std::ceil((std::abs(cs) * p->drill()->x() +
                                         std::abs(sn) * p->drill()->y()) /
                                        2) +
                              2;
        const auto drill_dy = std::ceil((std::abs(sn) * p->drill()->x() +
                                         std::abs(cs) * p->drill()->y()) /
                                        2) +
                              2;
        const bool drilled = p->drill()->x() > 0 && p->drill()->y() > 0;
        Bounds bounds{x - dx, y - dy, x + dx, y + dy};
        if (drilled)
          bounds.merge({static_cast<int64_t>(std::floor(drill_x - drill_dx)),
                        static_cast<int64_t>(std::floor(drill_y - drill_dy)),
                        static_cast<int64_t>(std::ceil(drill_x + drill_dx)),
                        static_cast<int64_t>(std::ceil(drill_y + drill_dy))});
        index->entries.push_back(
            {bounds, i, drilled ? UINT32_MAX : p->copper_layers()});
        const long double hx = static_cast<long double>(p->size()->x()) / 2,
                          hy = static_cast<long double>(p->size()->y()) / 2;
        const bool supported =
            (p->shape() == ir::PadShape::Rect ||
             p->shape() == ir::PadShape::RoundRect ||
             p->shape() == ir::PadShape::Oval ||
             (p->shape() == ir::PadShape::Circle && hx == hy)) &&
            p->copper_offset()->x() == 0 && p->copper_offset()->y() == 0 &&
            p->drill_offset()->x() == 0 && p->drill_offset()->y() == 0;
        const auto corner = p->shape() == ir::PadShape::RoundRect
                                ? std::min(hx, hy) * 2 * p->roundrect_ratio()
                                : (p->shape() == ir::PadShape::Circle ||
                                           p->shape() == ir::PadShape::Oval
                                       ? std::min(hx, hy)
                                       : 0);
        index->prepared.push_back(
            {static_cast<long double>(x), static_cast<long double>(y), cs, sn,
             hx, hy, corner, drill_x, drill_y,
             static_cast<long double>(p->drill()->x()) / 2,
             static_cast<long double>(p->drill()->y()) / 2,
             static_cast<long double>(
                 std::min(p->drill()->x(), p->drill()->y())) /
                 2,
             p->net(), p->copper_layers(), p->kind() == ir::PadType::Smd,
             p->kind() == ir::PadType::NonPlated, supported,
             p->via_in_pad() && p->kind() == ir::PadType::Smd});
      }
    }
    if (!index->entries.empty()) {
      index->nodes.reserve(index->entries.size() * 2);
      index->build(0, static_cast<uint32_t>(index->entries.size()));
    }
    std::shared_ptr<const SpatialIndex> empty;
    if (exchange_spatial(
            &pages[page]->spatial, &empty,
            std::shared_ptr<const SpatialIndex>(index)))
      return index;
    return empty; // a sibling candidate stored the same index meanwhile; use that one
  }
  size_t query(const Bounds &area, uint32_t layers, uint32_t *output) const {
    size_t count = 0;
    for (size_t i = 0; i < pages.size(); ++i)
      count += spatial(i)->query(area, layers, output + count);
    return count;
  }
  void set(uint32_t i, pcbdc_pose value) {
    require(i < db->design->components()->size(),
            "Component index out of range");
    coordinate(value.x);
    coordinate(value.y);
    require(value.bottom <= 1, "Invalid component side");
    auto c = db->design->components()->Get(i);
    auto d = c->domain();
    require(value.bottom == c->pose()->bottom(),
            "Changing authored assembly side is not permitted");
    require(db->variants[i].contains(value.angle_udeg),
            "Orientation outside declared domain");
    if (d->kind() == ir::DomainKind::Fixed)
      require(value.x == c->pose()->x() && value.y == c->pose()->y() &&
                  value.angle_udeg == c->pose()->angle_udeg(),
              "Fixed component cannot move");
    if (d->kind() == ir::DomainKind::Region) {
      auto a = d->points()->Get(0), b = d->points()->Get(1);
      require(value.x >= a->x() && value.x <= b->x() && value.y >= a->y() &&
                  value.y <= b->y(),
              "Position outside declared region");
    }
    if (d->kind() == ir::DomainKind::Segment ||
        d->kind() == ir::DomainKind::Edge) {
      ir::Point p(value.x, value.y);
      require(d->points()->size() == 2 &&
                  on_segment(*d->points()->Get(0), *d->points()->Get(1), p),
              "Position outside declared segment");
    }
    const auto old = pose(i);
    if (old.x == value.x && old.y == value.y &&
        old.angle_udeg == value.angle_udeg && old.bottom == value.bottom)
      return;
    require(d->kind() != ir::DomainKind::Near,
            "Near-domain mutation requires an anchor transaction, not yet "
            "supported");
    auto routing_bounds = [&](const pcbdc_pose &at) {
      Bounds bounds;
      // Include drills as well as copper, even on non-routing layers.
      for (uint32_t j = c->first_pad(); j < c->first_pad() + c->pad_count();
           ++j) {
        auto p = db->design->pads()->Get(j);
        const auto &local =
            db->variants[i].at(at.angle_udeg)->local[j - c->first_pad()];
        const auto r = std::max(
            {p->size()->x(), p->size()->y(), p->drill()->x(), p->drill()->y()});
        const auto offset = std::abs(p->copper_offset()->x()) +
                            std::abs(p->copper_offset()->y()) +
                            std::abs(p->drill_offset()->x()) +
                            std::abs(p->drill_offset()->y());
        const auto halo = r + offset + 2;
        auto x = at.x + local.x, y = at.y + local.y;
        bounds.merge({x - halo, y - halo, x + halo, y + halo});
      }
      for (auto ex : *db->design->exclusions())
        if (ex->anchor() == static_cast<int32_t>(i) &&
            (ex->kind()->str() == "copper" || ex->kind()->str() == "rf" ||
             ex->kind()->str() == "net-copper")) {
          const auto [cs, sn] = rotation_basis(at.angle_udeg);
          for (auto p : *ex->polygon()->vertices()) {
            double x = double(p->x()),
                   y = double(p->y()) * (at.bottom ? -1 : 1);
            auto px = at.x + std::llround(cs * x + sn * y),
                 py = at.y + std::llround(-sn * x + cs * y);
            bounds.merge({px - 2, py - 2, px + 2, py + 2});
          }
        }
      if (bounds.x1 > bounds.x2)
        bounds = {at.x, at.y, at.x, at.y};
      return bounds;
    };
    if (routing) {
      if (!dirty) {
        dirty = std::make_shared<DirtyState>();
        dirty->base_pose_digest = pose_digest();
      } else if (dirty.use_count() > 1)
        dirty = std::make_shared<DirtyState>(*dirty);
      auto found =
          std::find_if(dirty->regions.begin(), dirty->regions.end(),
                       [&](const auto &r) { return r.component == i; });
      if (found == dirty->regions.end())
        dirty->regions.push_back(
            {i, routing_bounds(old), routing_bounds(value)});
      else
        found->after = routing_bounds(value);
    }
    auto &page = pages[i / page_size];
    if (page.use_count() > 1) {
      page = std::make_shared<Page>(*page);
      ++copied_pages;
    }
    std::fill(std::begin(value.reserved), std::end(value.reserved), uint8_t(0));
    page->poses[i % page_size] = value;
    repair_contract.reset(); // the contract was checked at the old placement
    store_spatial(
        &page->spatial,
        std::shared_ptr<const SpatialIndex>()); // Rebuild this page only; every
                                                // sibling retains its valid
                                                // index.
  }
  std::string pose_digest() const {
    Hash h;
    h.add(db->digest.data(), db->digest.size());
    for (size_t i = 0; i < db->design->components()->size(); ++i) {
      auto p = pose(i);
      h.integer(static_cast<uint64_t>(p.x));
      h.integer(static_cast<uint64_t>(p.y));
      h.integer(static_cast<uint32_t>(p.angle_udeg), 4);
      h.integer(p.bottom, 1);
    }
    return h.finish();
  }
  std::string digest() const {
    if (!has_routing_geometry(routing))
      return pose_digest();
    Hash h;
    auto poses = pose_digest();
    h.add(poses.data(), poses.size());
    physical_routing_hash(h, routing);
    return h.finish();
  }
  int64_t hpwl() const {
    int64_t total = 0;
    for (size_t n = 0; n + 1 < db->net_offsets.size(); ++n) {
      const auto first = db->net_offsets[n], last = db->net_offsets[n + 1];
      if (last - first < 2)
        continue;
      auto p = pad(db->net_pads[first]);
      int64_t x1 = p.x, x2 = p.x, y1 = p.y, y2 = p.y;
      for (auto i = first + 1; i < last; ++i) {
        p = pad(db->net_pads[i]);
        x1 = std::min(x1, p.x);
        x2 = std::max(x2, p.x);
        y1 = std::min(y1, p.y);
        y2 = std::max(y2, p.y);
      }
      require(total <=
                  std::numeric_limits<int64_t>::max() - (x2 - x1) - (y2 - y1),
              "Wire length accumulator overflow");
      total += (x2 - x1) + (y2 - y1);
    }
    return total;
  }
};

// ---- Part 11: saving ----
// publish() writes a file atomically (temporary file, fsync, rename, fsync of the directory).
// save() serializes poses, copper, repair contract, package and access state as an
// ir::CandidateState; pcbdc_restore (database.cpp) reads it back. The global plan is not saved.
inline void publish(const char *path, const uint8_t *data, size_t size) {
  require(path && *path, "Empty snapshot path");
  std::filesystem::path target(path);
  auto parent = target.parent_path();
  if (parent.empty())
    parent = ".";
  std::string pattern =
      (parent / ("." + target.filename().string() + ".XXXXXX")).string();
  std::vector<char> temporary(pattern.begin(), pattern.end());
  temporary.push_back('\0');
  int fd = ::mkstemp(temporary.data());
  require(fd >= 0, "Cannot create snapshot staging file");
  try {
    size_t position = 0;
    while (position < size) {
      auto n = ::write(fd, data + position, size - position);
      if (n < 0 && errno == EINTR)
        continue;
      require(n > 0, "Cannot write snapshot");
      position += static_cast<size_t>(n);
    }
    require(::fsync(fd) == 0, "Cannot sync snapshot");
    int close_status = ::close(fd);
    fd = -1;
    require(close_status == 0, "Cannot close snapshot");
    require(::rename(temporary.data(), path) == 0, "Cannot publish snapshot");
    int directory = ::open(parent.c_str(), O_RDONLY | O_CLOEXEC);
    require(directory >= 0, "Cannot open snapshot directory");
    auto status = ::fsync(directory);
    ::close(directory);
    require(status == 0, "Cannot sync snapshot directory");
  } catch (...) {
    if (fd >= 0)
      ::close(fd);
    ::unlink(temporary.data());
    throw;
  }
}

inline void save(const Candidate &candidate, const char *path) {
  flatbuffers::FlatBufferBuilder builder;
  std::vector<ir::Pose> poses;
  poses.reserve(candidate.db->design->components()->size());
  for (uint32_t i = 0; i < candidate.db->design->components()->size(); ++i) {
    auto p = candidate.pose(i);
    poses.emplace_back(p.x, p.y, p.angle_udeg, p.bottom);
  }
  auto source = builder.CreateString(candidate.db->digest),
       digest = builder.CreateString(candidate.digest());
  auto pose_vector = builder.CreateVectorOfStructs(poses);
  const auto routing = save_routing(builder, candidate);
  const auto contract = save_repair_contract(builder, candidate);
  const auto packages = save_packages(builder, candidate);
  const auto access = save_access(builder, candidate);
  ir::CandidateStateBuilder state(builder);
  state.add_major(1);
  state.add_design_digest(source);
  state.add_physical_digest(digest);
  state.add_poses(pose_vector);
  state.add_copper(routing.copper);
  state.add_connected_pads(routing.connected);
  state.add_attempted_pads(routing.attempted);
  state.add_roots(routing.roots);
  state.add_repair_contract(contract);
  state.add_package_store(packages);
  state.add_access_store(access);
  state.add_routing_pose_digest(routing.poses);
  state.add_routing_state_digest(routing.state_digest);
  if (routing.context)
    state.add_route_context(&*routing.context);
  state.add_evaluator_key(routing.evaluator_key);
  state.add_evaluation_flags(routing.flags);
  if (candidate.routing)
    state.add_evaluation_version(candidate.access ? 7 : candidate.packages ? 6 : 5);
  state.add_evaluation_key(routing.evaluation_key);
  state.add_evaluation_meta(routing.meta);
  auto root = state.Finish();
  ir::FinishCandidateStateBuffer(builder, root);
  publish(path, builder.GetBufferPointer(), builder.GetSize());
}

inline std::string report(const Candidate &candidate) {
  const auto &db = *candidate.db;
  size_t shared = 0;
  for (const auto &p : candidate.pages)
    if (p.use_count() > 1)
      ++shared;
  std::ostringstream out;
  // hpwl_nm is a diagnostic; nothing in the engine optimises or accepts by it.
  out << "{\"components\":" << db.design->components()->size()
      << ",\"pads\":" << db.design->pads()->size()
      << ",\"nets\":" << db.design->nets()->size() << ",\"planes\":"
      << (db.design->planes() ? db.design->planes()->size() : 0)
      << ",\"mapped_bytes\":" << db.mapping.size
      << ",\"orientation_cache_bytes\":" << db.variant_bytes
      << ",\"candidate_pages\":" << candidate.pages.size()
      << ",\"shared_pages\":" << shared
      << ",\"copied_pages\":" << candidate.copied_pages
      << ",\"dirty_components\":"
      << (candidate.dirty ? candidate.dirty->regions.size() : 0)
      << ",\"page_bytes\":" << sizeof(Page)
      << ",\"hpwl_nm\":" << candidate.hpwl() << ",\"design_digest\":\""
      << db.digest << "\",\"physical_digest\":\"" << candidate.digest()
      << "\",\"pose_digest\":\"" << candidate.pose_digest()
      << "\",\"status\":\""
      << (candidate.routing ? "native-routing-proposal" : "unplaced-unrouted")
      << "\",\"heuristic_steering_enabled\":false}";
  return out.str();
}
// ---- Part 12: guard and the C handles ----
// Every exported function runs its body inside guard(): it clears last_error, and on an
// exception stores the message and returns the fallback (NULL or -1).
template <class Function, class Result>
Result guard(Function &&function, Result fallback) noexcept {
  try {
    last_error.clear();
    return function();
  } catch (const Unsupported &e) {
    last_error = "unsupported: " + std::string(e.what());
  } catch (const std::exception &e) {
    last_error = e.what();
  } catch (...) {
    last_error = "Unknown native error";
  }
  return fallback;
}
} // namespace pcbdc::native

using namespace pcbdc::native;

struct pcbdc_database {
  std::shared_ptr<const Database> value;
};
struct pcbdc_candidate {
  Candidate value;
};
struct pcbdc_cancel {
  std::atomic<bool> requested{false};
};
