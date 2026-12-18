/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#pragma once

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

#include <fmt/format.h>
#include <folly/hash/Hash.h>

namespace facebook::ucachebench {

inline uint64_t workloadHash(uint64_t value) {
  value = (value ^ (value >> 30)) * 0xbf58476d1ce4e5b9ULL;
  value = (value ^ (value >> 27)) * 0x94d049bb133111ebULL;
  return value ^ (value >> 31);
}

inline std::string numberedKey(uint64_t id, uint32_t size) {
  auto key = fmt::format("key_{:020d}", id);
  for (uint32_t i = 0; key.size() < size; ++i) {
    key.push_back('a' + (id + i) % 26);
  }
  return key;
}

inline constexpr const char* kWorkloadValueTokens[] = {
    "user_id",      "session",  "timestamp",  "region",     "payload",
    "metadata",     "version",  "checksum",   "attributes", "profile",
    "account",      "status",   "created_at", "updated_at", "expires",
    "content_type", "encoding", "compressed", "shard",      "replica",
    "true",         "false",    "null",       "value",
};
constexpr size_t kNumWorkloadValueTokens =
    sizeof(kWorkloadValueTokens) / sizeof(kWorkloadValueTokens[0]);

inline std::string makeCompressibleValue(uint32_t valueSize, uint64_t seed) {
  std::string value;
  value.reserve(valueSize + 16);
  uint64_t h = seed ? seed : 0x9E3779B97F4A7C15ULL;
  while (value.size() < valueSize) {
    h = folly::hash::twang_mix64(h);
    value += kWorkloadValueTokens[h % kNumWorkloadValueTokens];
    value.push_back((h & 1) ? '=' : ',');
  }
  value.resize(valueSize);
  return value;
}

struct ObjectSizeDistribution {
  std::array<double, 4> percentiles{};
  uint32_t keySize{24};
  std::string json;

  static ObjectSizeDistribution load(const std::string& path);

  uint32_t sample(double quantile) const {
    constexpr std::array<double, 6> cuts{0, .5, .75, .95, .99, 1};
    const std::array<double, 6> sizes{
        0,
        percentiles[0],
        percentiles[1],
        percentiles[2],
        percentiles[3],
        1.5 * percentiles[3]};
    const auto upper = std::upper_bound(cuts.begin(), cuts.end(), quantile);
    const size_t bucket = std::clamp<size_t>(upper - cuts.begin(), 1, 5);
    const double t =
        (quantile - cuts[bucket - 1]) / (cuts[bucket] - cuts[bucket - 1]);
    return static_cast<uint32_t>(std::clamp(
        sizes[bucket - 1] + t * (sizes[bucket] - sizes[bucket - 1]),
        1.0,
        65000.0));
  }

  uint32_t sizeForKey(uint64_t id) const {
    return sample((workloadHash(id) >> 11) * 0x1.0p-53);
  }
};

inline uint64_t getRangeSize(uint64_t residentKeys, double targetHitRatio) {
  if (residentKeys == 0 || !std::isfinite(targetHitRatio) ||
      targetHitRatio <= 0 || targetHitRatio > 1) {
    throw std::invalid_argument("Invalid resident key count or hit ratio");
  }
  const long double size = std::ceil(residentKeys / targetHitRatio);
  if (size > std::numeric_limits<int64_t>::max()) {
    throw std::overflow_error("GET range exceeds signed 64-bit keys");
  }
  return static_cast<uint64_t>(size);
}

class PopulationPlan {
 public:
  PopulationPlan(
      std::vector<uint32_t> allocSizes,
      uint64_t slabBytes,
      uint64_t memoryBytes)
      : allocSizes_(std::move(allocSizes)),
        counts_(allocSizes_.size()),
        slabBytes_(slabBytes),
        maxSlabs_(slabBytes == 0 ? 0 : memoryBytes / slabBytes) {
    if (allocSizes_.empty() || maxSlabs_ == 0 ||
        !std::is_sorted(allocSizes_.begin(), allocSizes_.end()) ||
        allocSizes_.front() == 0 || allocSizes_.back() > slabBytes) {
      throw std::invalid_argument("Invalid population allocation budget");
    }
  }

  bool add(uint32_t requiredSize) {
    const auto it =
        std::lower_bound(allocSizes_.begin(), allocSizes_.end(), requiredSize);
    if (it == allocSizes_.end()) {
      throw std::invalid_argument("Object exceeds maximum allocation size");
    }
    const size_t index = it - allocSizes_.begin();
    const uint64_t slots = slabBytes_ / *it;
    if (counts_[index] % slots == 0) {
      if (slabs_ == maxSlabs_) {
        return false;
      }
      ++slabs_;
    }
    ++counts_[index];
    ++keys_;
    return true;
  }

  uint64_t keys() const {
    return keys_;
  }

 private:
  std::vector<uint32_t> allocSizes_;
  std::vector<uint64_t> counts_;
  uint64_t slabBytes_;
  uint64_t maxSlabs_;
  uint64_t slabs_{0};
  uint64_t keys_{0};
};

} // namespace facebook::ucachebench
