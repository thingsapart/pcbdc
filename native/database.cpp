// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Translation unit 1 of 4: the part of the C interface that needs only the data model.
//
// Includes engine.hpp and nothing else. Defines the two thread-local strings behind every
// report and error message (response, last_error) and these exported functions, in order:
// version and layout checks, pcbdc_last_error, engine options, opening a database, creating,
// copying and releasing candidates, reading and setting poses and pads, saving and restoring a
// candidate, the candidate report and a small benchmark.
//
// Every function body runs inside guard() (engine.hpp), which turns an exception into the
// failure value and stores its message for pcbdc_last_error.
#include "engine.hpp"

thread_local std::string pcbdc::native::last_error;
thread_local std::string pcbdc::native::response;

extern "C" {
uint32_t pcbdc_abi_version(void) { return PCBDC_ABI_VERSION; }
const char *pcbdc_build_fingerprint(void) { return PCBDC_BUILD_FINGERPRINT; }
int pcbdc_abi_layout(uint32_t *output, size_t count) {
  return guard(
      [&] {
        require(output && count == 6, "Invalid ABI layout query");
        output[0] = sizeof(pcbdc_point);
        output[1] = sizeof(pcbdc_pose);
        output[2] = sizeof(pcbdc_pad_record);
        output[3] = sizeof(pcbdc_copper);
        output[4] = sizeof(pcbdc_route_options);
        output[5] = sizeof(pcbdc_global_options);
        return 0;
      },
      -1);
}
const char *pcbdc_last_error(void) { return last_error.c_str(); }
int pcbdc_set_option(const char *name, const char *value) {
  return guard(
      [&] {
        require(name && pcbdc::option_info(name), "Unknown engine option");
        auto &store = pcbdc::options();
        std::lock_guard<std::mutex> lock(store.guard);
        if (value)
          store.values[name] = value;
        else
          store.values.erase(name);
        return 0;
      },
      -1);
}
const char *pcbdc_options(void) {
  return guard(
      [&] {
        auto quote = [](const std::string &text) {
          std::string out = "\"";
          for (const char c : text) {
            if (c == '"' || c == '\\')
              out += '\\';
            if (static_cast<unsigned char>(c) >= 0x20)
              out += c;
          }
          return out + "\"";
        };
        std::string out = "{\"known\":[";
        bool first = true;
        for (const auto &info : pcbdc::option_table) {
          out += std::string(first ? "" : ",") + "{\"name\":" + quote(info.name) + ",\"kind\":" + quote(info.kind) + ",\"text\":" + quote(info.text) + "}";
          first = false;
        }
        out += "],\"set\":{";
        auto &store = pcbdc::options();
        std::lock_guard<std::mutex> lock(store.guard);
        first = true;
        for (const auto &[name, value] : store.values) {
          out += std::string(first ? "" : ",") + quote(name) + ":" + quote(value);
          first = false;
        }
        response = out + "},\"design_generation\":" + std::to_string(pcbdc::design_generation().load()) + "}";
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
pcbdc_database *pcbdc_open(const char *path) {
  return guard(
      [&] { return new pcbdc_database{std::make_shared<Database>(path)}; },
      static_cast<pcbdc_database *>(nullptr));
}
void pcbdc_close(pcbdc_database *db) { delete db; }
pcbdc_candidate *pcbdc_create(pcbdc_database *db) {
  return guard(
      [&] {
        require(db, "Null database");
        return new pcbdc_candidate{Candidate(db->value)};
      },
      static_cast<pcbdc_candidate *>(nullptr));
}
pcbdc_candidate *pcbdc_fork(const pcbdc_candidate *candidate) {
  return guard(
      [&] {
        require(candidate, "Null candidate");
        auto result = new pcbdc_candidate{candidate->value};
        result->value.copied_pages = 0;
        return result;
      },
      static_cast<pcbdc_candidate *>(nullptr));
}
void pcbdc_drop(pcbdc_candidate *candidate) { delete candidate; }
int pcbdc_counts(const pcbdc_candidate *candidate, uint32_t *output, size_t count) {
  return guard(
      [&] {
        require(candidate && output && count == 3, "Invalid counts query");
        auto d = candidate->value.db->design;
        output[0] = d->components()->size();
        output[1] = d->pads()->size();
        output[2] = d->nets()->size();
        return 0;
      },
      -1);
}
int pcbdc_set_pose(pcbdc_candidate *candidate, uint32_t index, pcbdc_pose pose) {
  return guard(
      [&] {
        require(candidate, "Null candidate");
        candidate->value.set(index, pose);
        return 0;
      },
      -1);
}
int pcbdc_get_poses(const pcbdc_candidate *candidate, pcbdc_pose *output, size_t count) {
  return guard(
      [&] {
        require(candidate && output, "Null pose query");
        require(count == candidate->value.db->design->components()->size(),
                "Pose buffer size mismatch");
        for (size_t i = 0; i < count; ++i)
          output[i] = candidate->value.pose(i);
        return 0;
      },
      -1);
}
int pcbdc_get_pads(const pcbdc_candidate *candidate, pcbdc_point *output, size_t count) {
  return guard(
      [&] {
        require(candidate && output, "Null pad query");
        require(count == candidate->value.db->design->pads()->size(),
                "Pad buffer size mismatch");
        for (size_t i = 0; i < count; ++i)
          output[i] = candidate->value.pad(i);
        return 0;
      },
      -1);
}
int pcbdc_pad_records(const pcbdc_candidate *candidate, pcbdc_pad_record *output,
                   size_t count) {
  return guard(
      [&] {
        require(candidate && output, "Null pad record query");
        const auto &c = candidate->value;
        require(count == c.db->design->pads()->size(),
                "Pad record count mismatch");
        for (uint32_t i = 0; i < count; ++i) {
          auto p = c.db->design->pads()->Get(i);
          auto at = c.pad(i);
          output[i] = {at.x,
                       at.y,
                       p->size()->x(),
                       p->size()->y(),
                       p->drill()->x(),
                       p->drill()->y(),
                       p->net(),
                       p->component(),
                       p->copper_layers(),
                       static_cast<uint8_t>(p->shape()),
                       static_cast<uint8_t>(p->kind()),
                       {0, 0}};
        }
        return 0;
      },
      -1);
}
int pcbdc_query_pads(const pcbdc_candidate *candidate, uint32_t layers, int64_t x1,
                  int64_t y1, int64_t x2, int64_t y2, uint32_t *output,
                  size_t capacity) {
  return guard(
      [&] {
        require(candidate && output, "Null spatial query");
        require(capacity >= candidate->value.db->design->pads()->size(),
                "Spatial output capacity too small");
        coordinate(x1);
        coordinate(y1);
        coordinate(x2);
        coordinate(y2);
        require(layers && x1 <= x2 && y1 <= y2, "Invalid spatial query");
        return static_cast<int>(
            candidate->value.query({x1, y1, x2, y2}, layers, output));
      },
      -1);
}
int pcbdc_save(const pcbdc_candidate *candidate, const char *path) {
  return guard(
      [&] {
        require(candidate, "Null candidate");
        save(candidate->value, path);
        return 0;
      },
      -1);
}
pcbdc_candidate *pcbdc_restore(pcbdc_database *db, const char *path) {
  return guard(
      [&] {
        require(db, "Null database");
        Mapping mapping(path);
        flatbuffers::Verifier verifier(mapping.bytes(), mapping.size);
        require(ir::VerifyCandidateStateBuffer(verifier), "Invalid snapshot");
        auto state = ir::GetCandidateState(mapping.bytes());
        require(state->major() == 1 &&
                    state->design_digest()->str() == db->value->digest,
                "Snapshot design/version mismatch");
        require(state->poses()->size() ==
                    db->value->design->components()->size(),
                "Snapshot component count mismatch");
        auto result =
            std::make_unique<pcbdc_candidate>(pcbdc_candidate{Candidate(db->value)});
        for (uint32_t i = 0; i < state->poses()->size(); ++i) {
          auto p = state->poses()->Get(i);
          result->value.set(i, {p->x(),
                                p->y(),
                                p->angle_udeg(),
                                static_cast<uint8_t>(p->bottom()),
                                {0, 0, 0}});
        }
        restore_routing(result->value, state);
        restore_repair_contract(result->value, state->repair_contract());
        require((state->evaluation_version() == 6 ||
                 (state->evaluation_version() == 7 && state->package_store())) == bool(state->package_store()),
                "Package snapshot version/ownership mismatch");
        restore_packages(result->value, state->package_store());
        require((state->evaluation_version() == 7) == bool(state->access_store()),
                "Access snapshot version/ownership mismatch");
        restore_access(result->value,state->access_store());
        require(result->value.digest() == state->physical_digest()->str(),
                "Snapshot physical digest mismatch");
        return result.release();
      },
      static_cast<pcbdc_candidate *>(nullptr));
}
const char *pcbdc_report(const pcbdc_candidate *candidate) {
  return guard(
      [&] {
        require(candidate, "Null candidate");
        response = report(candidate->value);
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
const char *pcbdc_benchmark(const pcbdc_candidate *candidate, uint32_t repeats) {
  return guard(
      [&] {
        require(candidate && repeats > 0 && repeats <= 10'000'000,
                "Invalid benchmark request");
        const auto start = std::chrono::steady_clock::now();
        uint64_t checksum = 0;
        for (uint32_t i = 0; i < repeats; ++i) {
          Candidate child = candidate->value;
          checksum += static_cast<uint64_t>(
              child.pose(i % child.db->design->components()->size()).x);
        }
        const auto fork_end = std::chrono::steady_clock::now();
        for (uint32_t i = 0; i < repeats; ++i)
          checksum += static_cast<uint64_t>(candidate->value.hpwl());
        const auto end = std::chrono::steady_clock::now();
        std::vector<uint32_t> hits(candidate->value.db->design->pads()->size());
        const auto np = hits.size();
        if (np)
          candidate->value.query({0, 0, 0, 0}, UINT32_MAX, hits.data());
        const auto query_start = std::chrono::steady_clock::now();
        if (np)
          for (uint32_t i = 0; i < repeats; ++i) {
            auto p = candidate->value.pad(i % np);
            checksum += candidate->value.query(
                {p.x - 25000, p.y - 25000, p.x + 25000, p.y + 25000},
                UINT32_MAX, hits.data());
          }
        const auto query_end = std::chrono::steady_clock::now();
        std::ostringstream out;
        out << "{\"repeats\":" << repeats << ",\"fork_ns\":"
            << std::chrono::duration<double, std::nano>(fork_end - start)
                       .count() /
                   repeats
            << ",\"all_net_hpwl_ns\":"
            << std::chrono::duration<double, std::nano>(end - fork_end)
                       .count() /
                   repeats
            << ",\"spatial_query_ns\":"
            << std::chrono::duration<double, std::nano>(query_end - query_start)
                       .count() /
                   repeats
            << ",\"checksum\":" << checksum
            << ",\"status\":\"database-only; no routing benchmark\"}";
        response = out.str();
        return response.c_str();
      },
      static_cast<const char *>(nullptr));
}
}
