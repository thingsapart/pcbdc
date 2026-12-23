// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

#pragma once
// Layout profile: one place for the numbers that decide how a board looks (placement grid,
// cluster slot geometry, objective weights, routing direction bias, and the "pretty" factors
// that trade a little objective cost for regular rows and quiet outer layers).
//
// Included by joint.hpp, placement.cpp and global.cpp, always after engine.hpp: it reads option
// LAYOUT_PROFILE through pcbdc::option and uses the standard headers engine.hpp brings in.
// LayoutProfile is declared in the global namespace.
//
// A default-constructed profile gives the engine's built-in behaviour. A JSON file named by
// option LAYOUT_PROFILE overrides individual fields. The file is one flat object: numbers,
// true/false and strings. Each consumer reads the profile once when it sets up.
//
// Parts: LayoutProfile; profile_detail (flat_json, parse); layout_profile(); snap_nm().
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <fstream>
#include <map>
#include <sstream>
#include <stdexcept>
#include <string>

struct LayoutProfile {
  std::string name = "default";
  // Placement: part origins snap to this grid during annealing and cluster
  // slotting (0 keeps the 1 um rounding).
  int64_t grid_nm = 0;
  // Cluster slot geometry (clusters.hpp).
  int64_t cluster_gap_nm = 600'000, cluster_channel_nm = 400'000, cluster_ring_nm = 1'500'000;
  bool cluster_uniform_pitch = false; // one slot pitch per cluster, anchored to the side centre
  bool cluster_stagger = false;       // row 1 offset by half a pitch (brick pattern)
  double row_penalty_nm = 1'500'000, step_penalty_nm = 100'000, orientation_penalty_nm = 0;
  // Joint objective multipliers (joint.hpp JointWeights).
  double weight_wirelength = 1, weight_relationship = 1, weight_cohesion = 1, weight_density = 1;
  // Routing look (global.cpp): preferred-axis penalty percent and via cost scale.
  uint32_t direction_bias = 0;
  double via_cost_scale = 1;
  // Pretty factors. Each is pretty x w_<factor> x a fixed base, so one scalar
  // sets how much looks may cost and the weights set the mix; a board can
  // override any of them (board.layout(...)). pretty = 0 is the default track.
  double pretty = 0;
  double w_grid = 1;          // final snap pass: objective budget per part
  double w_orientation = 1;   // one orientation per cluster row (base 0.5 mm)
  double w_perpendicular = 1; // long axis perpendicular to the owner's edge (base 1 mm)
  double w_rank = 1;          // small parts in row 0, large parts in row 1 (base 1.5 mm)
  double w_chain = 1;         // chained passives collinear (joint objective, per nm offset)
  double w_quiet_top = 1;     // long nets pay extra per top-layer step (base one step)
  bool grid_final_pass = true;        // snap after annealing (false: snap every move)
  int64_t quiet_top_length_nm = 5'000'000; // a net longer than this is "long"
  double factor(double w) const { return pretty * w; }
};

namespace profile_detail {
inline std::map<std::string, std::string> flat_json(const std::string &text) {
  std::map<std::string, std::string> out;
  size_t i = 0;
  auto skip = [&] {
    while (i < text.size() && (text[i] == ' ' || text[i] == '\n' || text[i] == '\r' || text[i] == '\t' || text[i] == ','))
      ++i;
  };
  skip();
  if (i >= text.size() || text[i] != '{')
    throw std::runtime_error("Layout profile must be a JSON object");
  ++i;
  for (;;) {
    skip();
    if (i >= text.size())
      throw std::runtime_error("Unterminated layout profile");
    if (text[i] == '}')
      break;
    if (text[i] != '"')
      throw std::runtime_error("Layout profile keys must be strings");
    const auto key_end = text.find('"', i + 1);
    if (key_end == std::string::npos)
      throw std::runtime_error("Unterminated layout profile key");
    const std::string key = text.substr(i + 1, key_end - i - 1);
    i = key_end + 1;
    skip();
    if (i >= text.size() || text[i] != ':')
      throw std::runtime_error("Layout profile key without value: " + key);
    ++i;
    skip();
    std::string value;
    if (i < text.size() && text[i] == '"') {
      const auto end = text.find('"', i + 1);
      if (end == std::string::npos)
        throw std::runtime_error("Unterminated layout profile string: " + key);
      value = text.substr(i + 1, end - i - 1);
      i = end + 1;
    } else {
      const auto start = i;
      while (i < text.size() && text[i] != ',' && text[i] != '}' && text[i] != '\n' && text[i] != ' ')
        ++i;
      value = text.substr(start, i - start);
      if (value.empty() || value[0] == '{' || value[0] == '[')
        throw std::runtime_error("Layout profile values must be flat: " + key);
    }
    out[key] = value;
  }
  return out;
}
inline LayoutProfile parse(const std::string &path) {
  std::ifstream in(path);
  if (!in)
    throw std::runtime_error("Layout profile not readable: " + path);
  std::stringstream buffer;
  buffer << in.rdbuf();
  LayoutProfile p;
  auto number = [&](const std::string &key, const std::string &v) {
    try {
      return std::stod(v);
    } catch (...) {
      throw std::runtime_error("Layout profile field is not a number: " + key);
    }
  };
  auto flag = [&](const std::string &key, const std::string &v) {
    if (v == "true" || v == "1")
      return true;
    if (v == "false" || v == "0")
      return false;
    throw std::runtime_error("Layout profile field is not a boolean: " + key);
  };
  for (const auto &[k, v] : flat_json(buffer.str())) {
    if (k == "name") p.name = v;
    else if (k == "grid_nm") p.grid_nm = int64_t(number(k, v));
    else if (k == "cluster_gap_nm") p.cluster_gap_nm = int64_t(number(k, v));
    else if (k == "cluster_channel_nm") p.cluster_channel_nm = int64_t(number(k, v));
    else if (k == "cluster_ring_nm") p.cluster_ring_nm = int64_t(number(k, v));
    else if (k == "cluster_uniform_pitch") p.cluster_uniform_pitch = flag(k, v);
    else if (k == "cluster_stagger") p.cluster_stagger = flag(k, v);
    else if (k == "row_penalty_nm") p.row_penalty_nm = number(k, v);
    else if (k == "step_penalty_nm") p.step_penalty_nm = number(k, v);
    else if (k == "orientation_penalty_nm") p.orientation_penalty_nm = number(k, v);
    else if (k == "weight_wirelength") p.weight_wirelength = number(k, v);
    else if (k == "weight_relationship") p.weight_relationship = number(k, v);
    else if (k == "weight_cohesion") p.weight_cohesion = number(k, v);
    else if (k == "weight_density") p.weight_density = number(k, v);
    else if (k == "direction_bias") p.direction_bias = uint32_t(std::clamp(number(k, v), 0.0, 400.0));
    else if (k == "via_cost_scale") p.via_cost_scale = number(k, v);
    else if (k == "pretty") p.pretty = number(k, v);
    else if (k == "w_grid") p.w_grid = number(k, v);
    else if (k == "w_orientation") p.w_orientation = number(k, v);
    else if (k == "w_perpendicular") p.w_perpendicular = number(k, v);
    else if (k == "w_rank") p.w_rank = number(k, v);
    else if (k == "w_chain") p.w_chain = number(k, v);
    else if (k == "w_quiet_top") p.w_quiet_top = number(k, v);
    else if (k == "grid_final_pass") p.grid_final_pass = flag(k, v);
    else if (k == "quiet_top_length_nm") p.quiet_top_length_nm = int64_t(number(k, v));
    else throw std::runtime_error("Unknown layout profile field: " + k);
  }
  if (p.grid_nm < 0 || p.cluster_gap_nm < 0 || p.cluster_channel_nm < 0 || p.cluster_ring_nm < 0 ||
      p.via_cost_scale <= 0 || p.weight_wirelength < 0 || p.weight_relationship < 0 ||
      p.weight_cohesion < 0 || p.weight_density < 0 || p.pretty < 0 || p.w_grid < 0 ||
      p.w_orientation < 0 || p.w_perpendicular < 0 || p.w_rank < 0 || p.w_chain < 0 ||
      p.w_quiet_top < 0 || p.quiet_top_length_nm < 0)
    throw std::runtime_error("Layout profile values out of range");
  return p;
}
} // namespace profile_detail

// The active profile. Read again when option LAYOUT_PROFILE changes (tests switch profiles
// inside one process) or a design is opened or closed. Not thread-safe: call it at setup, not from inner loops.
inline const LayoutProfile &layout_profile() {
  static std::string loaded_from;
  static uint64_t generation = UINT64_MAX;
  static LayoutProfile active;
  const char *env = pcbdc::option("LAYOUT_PROFILE");
  const std::string path = env ? env : "";
  // Read again for a new design too: a later run may write another profile at the same path.
  const uint64_t now = pcbdc::design_generation().load();
  if (path != loaded_from || now != generation) {
    active = path.empty() ? LayoutProfile{} : profile_detail::parse(path);
    loaded_from = path;
    generation = now;
  }
  return active;
}
// Origin rounding: the profile grid, or the engine's 1 um rounding.
inline int64_t snap_nm(int64_t v, int64_t grid) {
  if (grid > 1000)
    return int64_t(std::llround(double(v) / double(grid))) * grid;
  return v / 1000 * 1000;
}
