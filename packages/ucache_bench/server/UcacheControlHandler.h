/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#pragma once

#include <chrono>
#include <functional>
#include <map>
#include <string>

#include <folly/Synchronized.h>
#ifdef OSS_BUILD
#include "../protocol/Workload.h"
#include "UcacheControl.h"
#else
#include "cea/chips/benchpress/packages/ucache_bench/protocol/Workload.h"
#include "cea/chips/benchpress/packages/ucache_bench/protocol/gen-cpp2/UcacheControl.h"
#endif

namespace facebook::ucachebench {

class UcacheControlHandler
    : public apache::thrift::ServiceHandler<UcacheControl> {
 public:
  using Clock = std::chrono::steady_clock;
  UcacheControlHandler(
      uint32_t expectedServers,
      std::string hostname,
      ObjectSizeDistribution distribution,
      std::function<Clock::time_point()> now = Clock::now,
      uint32_t adminPortOffset = 1);

  int64_t registerServer(int32_t port);
  void reportServerWarmup(int64_t serverId, int64_t memSize);
  void reportServerReady(int64_t serverId, int64_t keyMin, int64_t numKeys);
  void connectToServer(
      ServerAssignment& result,
      const std::string& token,
      int32_t preferredPort = 0);
  bool isPartyReady();
  void getKeyRange(KeyRange& result, int64_t clientId, double ratio);
  void getObjectSizeDist(std::string& result, int64_t clientId);
  void
  reportServerHealth(int64_t serverId, double cpuSeconds, int64_t rssBytes);
  void getStatus(std::vector<ServerStatus>& result);

  void async_eb_registerServer(
      apache::thrift::HandlerCallbackPtr<int64_t> callback,
      int32_t port) override;
  void async_eb_reportServerWarmup(
      apache::thrift::HandlerCallbackPtr<void> callback,
      int64_t id,
      int64_t memory) override;
  void async_eb_reportServerReady(
      apache::thrift::HandlerCallbackPtr<void> callback,
      int64_t id,
      int64_t keyMin,
      int64_t keys) override;
  void async_eb_connectToServer(
      apache::thrift::HandlerCallbackPtr<ServerAssignment> callback,
      const std::string& token,
      int32_t preferredPort) override;
  void async_eb_isPartyReady(
      apache::thrift::HandlerCallbackPtr<bool> callback) override;
  void async_eb_getKeyRange(
      apache::thrift::HandlerCallbackPtr<KeyRange> callback,
      int64_t client,
      double ratio) override;
  void async_eb_getObjectSizeDist(
      apache::thrift::HandlerCallbackPtr<std::string> callback,
      int64_t client) override;
  void async_eb_reportServerHealth(
      apache::thrift::HandlerCallbackPtr<void> callback,
      int64_t id,
      double cpu,
      int64_t rss) override;
  void async_eb_getStatus(
      apache::thrift::HandlerCallbackPtr<std::vector<ServerStatus>> callback)
      override;

 private:
  struct Instance {
    ServerStatus status;
    int64_t keyMin{0};
    Clock::time_point lastHeartbeat;
  };
  struct State {
    std::map<int64_t, Instance> instances;
    std::map<int64_t, int64_t> clients;
    std::map<std::string, ServerAssignment> assignments;
    int64_t nextClientId{1};
  };

  uint32_t expectedServers_;
  std::string hostname_;
  ObjectSizeDistribution distribution_;
  uint32_t adminPortOffset_;
  std::function<Clock::time_point()> now_;
  folly::Synchronized<State> state_;

  bool healthy(const Instance& instance) const;
  bool ready(const State& state) const;
};

} // namespace facebook::ucachebench
