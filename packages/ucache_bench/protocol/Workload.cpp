/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#include "Workload.h"

#include <fstream>
#include <iterator>

#include <folly/json.h>

namespace facebook::ucachebench {

ObjectSizeDistribution ObjectSizeDistribution::load(const std::string& path) {
  std::ifstream file(path);
  if (!file) {
    throw std::runtime_error("Cannot read object-size distribution: " + path);
  }
  ObjectSizeDistribution result;
  result.json.assign(
      std::istreambuf_iterator<char>(file), std::istreambuf_iterator<char>());
  const auto config = folly::parseJson(result.json);
  const double getRatio = config["get_ratio"].asDouble();
  const double keySize = getRatio * config["get_key_size_avg"].asDouble() +
      (1 - getRatio) * config["set_key_size_avg"].asDouble();
  if (!std::isfinite(getRatio) || getRatio < 0 || getRatio > 1 ||
      !std::isfinite(keySize) || keySize < 1 || keySize > 255) {
    throw std::invalid_argument("Invalid operation ratio or key size");
  }
  result.keySize = std::max(24u, static_cast<uint32_t>(keySize));
  size_t i = 0;
  double previous = 0;
  for (const auto* name :
       {"set_value_size_p50",
        "set_value_size_p75",
        "set_value_size_p95",
        "set_value_size_p99"}) {
    const double value = config[name].asDouble();
    if (!std::isfinite(value) || value < previous) {
      throw std::invalid_argument("Invalid object-size percentiles");
    }
    result.percentiles[i++] = value;
    previous = value;
  }
  return result;
}

} // namespace facebook::ucachebench
