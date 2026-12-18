/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#include <gtest/gtest.h>

#include <folly/testing/TestUtil.h>
#include <fstream>

#include "cea/chips/benchpress/packages/ucache_bench/protocol/Workload.h"
#include "cea/chips/benchpress/packages/ucache_bench/server/UcacheBenchServer.h"

namespace facebook::ucachebench {

TEST(PopulationPlanTest, RespectsSeparateAllocationClassSlabs) {
  PopulationPlan plan({64, 128}, 256, 512);
  EXPECT_TRUE(plan.add(64));
  EXPECT_TRUE(plan.add(128));
  EXPECT_TRUE(plan.add(128));
  EXPECT_FALSE(plan.add(128));
  EXPECT_TRUE(plan.add(64));
  EXPECT_EQ(4, plan.keys());
}

TEST(PopulationPlanTest, RejectsInvalidAllocationBudgets) {
  EXPECT_THROW(PopulationPlan({}, 256, 512), std::invalid_argument);
  EXPECT_THROW(PopulationPlan({0, 64}, 256, 512), std::invalid_argument);
  EXPECT_THROW(PopulationPlan({128, 64}, 256, 512), std::invalid_argument);
  EXPECT_THROW(PopulationPlan({512}, 256, 512), std::invalid_argument);
  EXPECT_THROW(PopulationPlan({64}, 0, 512), std::invalid_argument);
  EXPECT_THROW(PopulationPlan({64}, 256, 128), std::invalid_argument);
  PopulationPlan plan({64, 128}, 256, 512);
  EXPECT_THROW(plan.add(129), std::invalid_argument);
}

TEST(WorkloadTest, LoadsWeightedKeySizeAndObjectPercentiles) {
  folly::test::TemporaryFile file;
  const std::string json =
      R"({"get_ratio":0.75,"get_key_size_avg":40,"set_key_size_avg":80,"set_value_size_p50":100,"set_value_size_p75":200,"set_value_size_p95":400,"set_value_size_p99":800})";
  std::ofstream(file.path().string()) << json;
  const auto sizes = ObjectSizeDistribution::load(file.path().string());
  EXPECT_EQ(50, sizes.keySize);
  EXPECT_EQ((std::array<double, 4>{100, 200, 400, 800}), sizes.percentiles);
  EXPECT_EQ(json, sizes.json);
  EXPECT_EQ(100, sizes.sample(.5));
  EXPECT_EQ(200, sizes.sample(.75));
  EXPECT_EQ(400, sizes.sample(.95));
  EXPECT_EQ(800, sizes.sample(.99));
  EXPECT_EQ(1, sizes.sample(0));
  EXPECT_EQ(1200, sizes.sample(1));
  std::ofstream(file.path().string())
      << R"({"get_ratio":1,"get_key_size_avg":8,"set_key_size_avg":8,"set_value_size_p50":100,"set_value_size_p75":200,"set_value_size_p95":400,"set_value_size_p99":800})";
  EXPECT_EQ(24, ObjectSizeDistribution::load(file.path().string()).keySize);
}

TEST(WorkloadTest, RejectsUnreadableAndInvalidDistributions) {
  folly::test::TemporaryDirectory directory;
  EXPECT_THROW(
      ObjectSizeDistribution::load((directory.path() / "missing").string()),
      std::runtime_error);
  folly::test::TemporaryFile file;
  for (
      const auto* json :
      {R"({"get_ratio":2,"get_key_size_avg":40,"set_key_size_avg":80})",
       R"({"get_ratio":1,"get_key_size_avg":0,"set_key_size_avg":80})",
       R"({"get_ratio":1,"get_key_size_avg":256,"set_key_size_avg":80})",
       R"({"get_ratio":1,"get_key_size_avg":40,"set_key_size_avg":80,"set_value_size_p50":200,"set_value_size_p75":100,"set_value_size_p95":400,"set_value_size_p99":800})"}) {
    std::ofstream(file.path().string()) << json;
    EXPECT_THROW(
        ObjectSizeDistribution::load(file.path().string()),
        std::invalid_argument);
  }
  std::ofstream(file.path().string()) << "{";
  EXPECT_THROW(
      ObjectSizeDistribution::load(file.path().string()), std::exception);
}

TEST(WorkloadTest, RejectsGetKeyRangeOverflow) {
  EXPECT_THROW(
      getRangeSize(std::numeric_limits<int64_t>::max(), .5),
      std::overflow_error);
}

TEST(WorkloadTest, KeyIdentityIncludesEveryDigit) {
  EXPECT_NE(
      numberedKey(1234567890123456789, 24),
      numberedKey(1234567890123456790, 24));
  EXPECT_EQ(43, numberedKey(123, 43).size());
  EXPECT_EQ(24, numberedKey(123, 8).size());
}

TEST(WorkloadTest, HitRatioControlsOnlyGetRange) {
  EXPECT_EQ(100, getRangeSize(84, .84));
  EXPECT_EQ(84, getRangeSize(84, 1));
  EXPECT_THROW(getRangeSize(84, 0), std::invalid_argument);
  EXPECT_THROW(getRangeSize(0, .84), std::invalid_argument);
  EXPECT_THROW(
      getRangeSize(84, std::numeric_limits<double>::quiet_NaN()),
      std::invalid_argument);
}

TEST(ServerPopulationTest, AdvertisedKeysAreResidentAfterParallelFill) {
  UcacheBenchConfig config;
  config.memory_mb = 64;
  config.hash_power = 16;
  config.hashtable_lock_power = 10;
  UcacheBenchServer server(config);
  std::atomic<bool> cancelled{false};
  const ObjectSizeDistribution sizes{{10, 20, 30, 40}, 43, "{}"};
  const auto keys = server.populate(100, sizes, 4, .95, cancelled);
  ASSERT_GT(keys, 0);
  for (uint64_t i = 0; i < keys; ++i) {
    UcbGetRequest request;
    request.key() = carbon::Keys<folly::IOBuf>(
        std::move(*folly::IOBuf::copyBuffer(numberedKey(100 + i, 43))));
    ASSERT_EQ(
        carbon::Result::FOUND, *server.processUcbGetSync(request).result());
  }
  UcbGetRequest missing;
  missing.key() = carbon::Keys<folly::IOBuf>(
      std::move(*folly::IOBuf::copyBuffer(numberedKey(100 + keys, 43))));
  EXPECT_EQ(
      carbon::Result::NOTFOUND, *server.processUcbGetSync(missing).result());
}

} // namespace facebook::ucachebench
