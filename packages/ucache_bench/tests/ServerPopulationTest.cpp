/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#include <gtest/gtest.h>

#include "cea/chips/benchpress/packages/ucache_bench/protocol/ControlClient.h"

#include "cea/chips/benchpress/packages/ucache_bench/protocol/Workload.h"
#include "cea/chips/benchpress/packages/ucache_bench/server/UcacheBenchServer.h"
#include "cea/chips/benchpress/packages/ucache_bench/server/UcacheControlHandler.h"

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

TEST(UcacheControlTest, ReadinessRequiresEveryExpectedHealthyInstance) {
  auto now = UcacheControlHandler::Clock::now();
  UcacheControlHandler handler(
      2, "server", {{10, 20, 30, 40}, 43, "{}"}, [&]() { return now; });
  const auto first = handler.registerServer(11212);
  handler.reportServerWarmup(first, 1024);
  handler.reportServerReady(first, 100, 84);
  EXPECT_FALSE(handler.isPartyReady());
  const auto second = handler.registerServer(11214);
  handler.reportServerWarmup(second, 1024);
  EXPECT_FALSE(handler.isPartyReady());
  handler.reportServerReady(second, 200, 84);
  EXPECT_TRUE(handler.isPartyReady());
  now += std::chrono::seconds(61);
  EXPECT_FALSE(handler.isPartyReady());
  handler.reportServerHealth(first, 1, 1024);
  EXPECT_FALSE(handler.isPartyReady());
  handler.reportServerHealth(second, 1, 1024);
  EXPECT_TRUE(handler.isPartyReady());
}

TEST(UcacheControlTest, BalancesAssignmentsAndPreservesResidentSetRange) {
  UcacheControlHandler handler(2, "server", {{10, 20, 30, 40}, 43, "{}"});
  for (const auto port : {11212, 11214}) {
    const auto id = handler.registerServer(port);
    handler.reportServerWarmup(id, 1024);
    handler.reportServerReady(id, 100, 84);
  }
  ServerAssignment first, second;
  handler.connectToServer(first);
  handler.connectToServer(second);
  EXPECT_NE(*first.serverId(), *second.serverId());
  EXPECT_EQ(*first.serverPort() + 1, *first.adminPort());
  KeyRange range;
  handler.getKeyRange(range, *first.clientId(), .84);
  EXPECT_EQ(100, *range.minKey());
  EXPECT_EQ(199, *range.maxKey());
  EXPECT_EQ(183, *range.setMaxKey());
  EXPECT_THROW(handler.registerServer(11216), std::invalid_argument);
  EXPECT_THROW(handler.getKeyRange(range, 999, .84), std::out_of_range);
}

TEST(UcacheControlTest, RejectsInvalidLifecycleTransitions) {
  UcacheControlHandler handler(1, "server", {{10, 20, 30, 40}, 43, "{}"});
  const auto id = handler.registerServer(11212);
  EXPECT_THROW(handler.reportServerReady(id, 0, 84), std::invalid_argument);
  EXPECT_EQ(id, handler.registerServer(11212));
  handler.reportServerWarmup(id, 1024);
  EXPECT_THROW(handler.reportServerReady(id, 0, 0), std::invalid_argument);
  handler.reportServerReady(id, 0, 84);
  EXPECT_THROW(handler.reportServerWarmup(id, 1024), std::invalid_argument);
}

TEST(UcacheControlTest, RetriedAssignmentDoesNotConsumeAnotherSlot) {
  UcacheControlHandler handler(2, "server", {{10, 20, 30, 40}, 43, "{}"});
  for (const auto port : {11212, 11214}) {
    const auto id = handler.registerServer(port);
    handler.reportServerWarmup(id, 1024);
    handler.reportServerWarmup(id, 1024);
    handler.reportServerReady(id, 100, 84);
    handler.reportServerReady(id, 100, 84);
  }
  ServerAssignment first, retry, second;
  handler.connectToServer(first, "first-client");
  handler.connectToServer(retry, "first-client");
  handler.connectToServer(second, "second-client");
  EXPECT_EQ(*first.clientId(), *retry.clientId());
  EXPECT_EQ(*first.serverId(), *retry.serverId());
  EXPECT_NE(*first.serverId(), *second.serverId());
}

TEST(ControlRetryTest, RecoversAfterTransientTimeout) {
  unsigned attempts = 0;
  unsigned reconnects = 0;
  std::vector<int64_t> delays;
  const auto result = retryControlRpc(
      "test",
      [&]() {
        if (++attempts < 3) {
          throw apache::thrift::transport::TTransportException("timeout");
        }
        return 42;
      },
      [&]() { ++reconnects; },
      [&](auto delay) { delays.push_back(delay.count()); });
  EXPECT_EQ(42, result);
  EXPECT_EQ(3, reconnects);
  EXPECT_EQ((std::vector<int64_t>{1, 2}), delays);
}

TEST(ControlRetryTest, ExhaustsFiveRetriesWithCappedBackoff) {
  unsigned attempts = 0;
  std::vector<int64_t> delays;
  EXPECT_THROW(
      retryControlRpc(
          "test",
          [&]() {
            ++attempts;
            throw apache::thrift::transport::TTransportException("timeout");
          },
          []() {},
          [&](auto delay) { delays.push_back(delay.count()); }),
      apache::thrift::transport::TTransportException);
  EXPECT_EQ(6, attempts);
  EXPECT_EQ((std::vector<int64_t>{1, 2, 4, 8, 10}), delays);
}

TEST(ControlRetryTest, DoesNotRetryApplicationErrors) {
  unsigned attempts = 0;
  EXPECT_THROW(
      retryControlRpc(
          "test",
          [&]() {
            ++attempts;
            throw std::invalid_argument("invalid request");
          },
          []() {},
          [](auto) { FAIL() << "Application errors must not sleep"; }),
      std::invalid_argument);
  EXPECT_EQ(1, attempts);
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
