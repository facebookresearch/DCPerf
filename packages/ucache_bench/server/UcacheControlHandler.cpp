/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#include "UcacheControlHandler.h"

#include <algorithm>
#include <limits>
#include <stdexcept>
#include <type_traits>

namespace facebook::ucachebench {

UcacheControlHandler::UcacheControlHandler(
    uint32_t expectedServers,
    std::string hostname,
    ObjectSizeDistribution distribution,
    std::function<Clock::time_point()> now,
    uint32_t adminPortOffset)
    : expectedServers_(expectedServers),
      hostname_(std::move(hostname)),
      distribution_(std::move(distribution)),
      adminPortOffset_(adminPortOffset),
      now_(std::move(now)) {
  if (expectedServers == 0 || hostname_.empty()) {
    throw std::invalid_argument("Expected servers and hostname are required");
  }
}

bool UcacheControlHandler::healthy(const Instance& instance) const {
  return now_() - instance.lastHeartbeat < std::chrono::seconds(60);
}

bool UcacheControlHandler::ready(const State& state) const {
  return state.instances.size() == expectedServers_ &&
      std::all_of(
             state.instances.begin(),
             state.instances.end(),
             [&](const auto& row) {
               return *row.second.status.state() == "ready" &&
                   healthy(row.second);
             });
}

int64_t UcacheControlHandler::registerServer(int32_t port) {
  if (port <= 0 || port > 65535 - adminPortOffset_) {
    throw std::invalid_argument("Invalid server port");
  }
  auto state = state_.wlock();
  for (const auto& [id, instance] : state->instances) {
    if (*instance.status.serverPort() == port) {
      return id;
    }
  }
  if (state->instances.size() == expectedServers_) {
    throw std::invalid_argument("More servers than expected");
  }
  const int64_t id = state->instances.size() + 1;
  auto& instance = state->instances[id];
  instance.status.serverId() = id;
  instance.status.serverPort() = port;
  instance.status.state() = "started";
  instance.lastHeartbeat = now_();
  return id;
}

void UcacheControlHandler::reportServerWarmup(int64_t id, int64_t memory) {
  if (memory <= 0) {
    throw std::invalid_argument("Invalid cache memory size");
  }
  auto state = state_.wlock();
  auto& instance = state->instances.at(id);
  if (*instance.status.state() == "warming-up" &&
      *instance.status.memoryBytes() == memory) {
    instance.lastHeartbeat = now_();
    return;
  }
  if (*instance.status.state() != "started") {
    throw std::invalid_argument("Server has already begun population");
  }
  instance.status.state() = "warming-up";
  instance.status.memoryBytes() = memory;
  instance.lastHeartbeat = now_();
}

void UcacheControlHandler::reportServerReady(
    int64_t id,
    int64_t keyMin,
    int64_t numKeys) {
  if (keyMin < 0 || numKeys <= 0 ||
      numKeys > std::numeric_limits<int64_t>::max() - keyMin) {
    throw std::invalid_argument("Invalid resident key range");
  }
  auto state = state_.wlock();
  auto& instance = state->instances.at(id);
  if (*instance.status.state() == "ready" && instance.keyMin == keyMin &&
      *instance.status.numKeys() == numKeys) {
    instance.lastHeartbeat = now_();
    return;
  }
  if (*instance.status.state() != "warming-up") {
    throw std::invalid_argument("Server must populate before reporting ready");
  }
  instance.keyMin = keyMin;
  instance.status.numKeys() = numKeys;
  instance.status.state() = "ready";
  instance.lastHeartbeat = now_();
}

void UcacheControlHandler::connectToServer(
    ServerAssignment& result,
    const std::string& token,
    int32_t preferredPort) {
  if (token.empty()) {
    throw std::invalid_argument(
        "Client assignment requires a stable, non-empty token");
  }
  auto state = state_.wlock();
  const auto found = state->assignments.find(token);
  if (found != state->assignments.end()) {
    result = found->second;
    return;
  }
  if (state->instances.size() != expectedServers_) {
    throw std::runtime_error("Waiting for expected server registrations");
  }
  auto selected = std::min_element(
      state->instances.begin(),
      state->instances.end(),
      [](const auto& lhs, const auto& rhs) {
        return *lhs.second.status.clients() < *rhs.second.status.clients();
      });
  if (preferredPort != 0) {
    selected = std::find_if(
        state->instances.begin(), state->instances.end(), [&](const auto& row) {
          return *row.second.status.serverPort() == preferredPort;
        });
    if (selected == state->instances.end()) {
      throw std::invalid_argument("Requested server port is not registered");
    }
  }
  const int64_t client = state->nextClientId++;
  state->clients[client] = selected->first;
  ++*selected->second.status.clients();
  result.clientId() = client;
  result.serverId() = selected->first;
  result.serverHostname() = hostname_;
  result.serverPort() = *selected->second.status.serverPort();
  result.adminPort() = *result.serverPort() + adminPortOffset_;
  state->assignments.emplace(token, result);
}

bool UcacheControlHandler::isPartyReady() {
  return ready(*state_.rlock());
}

void UcacheControlHandler::getKeyRange(
    KeyRange& result,
    int64_t client,
    double ratio) {
  auto state = state_.rlock();
  if (!ready(*state)) {
    throw std::runtime_error("Servers are not ready");
  }
  const auto& instance = state->instances.at(state->clients.at(client));
  const uint64_t size = getRangeSize(*instance.status.numKeys(), ratio);
  if (size > std::numeric_limits<int64_t>::max() - instance.keyMin) {
    throw std::overflow_error("GET range overflows key identifiers");
  }
  result.minKey() = instance.keyMin;
  result.maxKey() = instance.keyMin + size - 1;
  result.setMaxKey() = instance.keyMin + *instance.status.numKeys() - 1;
  result.keySize() = distribution_.keySize;
}

void UcacheControlHandler::getObjectSizeDist(
    std::string& result,
    int64_t client) {
  auto state = state_.rlock();
  state->clients.at(client);
  result = distribution_.json;
}

void UcacheControlHandler::reportServerHealth(
    int64_t id,
    double cpuSeconds,
    int64_t rssBytes) {
  if (!std::isfinite(cpuSeconds) || cpuSeconds < 0 || rssBytes < 0) {
    throw std::invalid_argument("Invalid resource metrics");
  }
  auto state = state_.wlock();
  auto& instance = state->instances.at(id);
  instance.status.cpuSeconds() = cpuSeconds;
  instance.status.rssBytes() = rssBytes;
  instance.lastHeartbeat = now_();
}

void UcacheControlHandler::getStatus(std::vector<ServerStatus>& result) {
  auto state = state_.rlock();
  result.clear();
  for (const auto& [id, instance] : state->instances) {
    result.push_back(instance.status);
    result.back().healthy() = healthy(instance);
  }
}

namespace {
template <typename T, typename F>
void respond(apache::thrift::HandlerCallbackPtr<T> callback, F operation) {
  try {
    if constexpr (std::is_void_v<T>) {
      operation();
      callback->done();
    } else {
      callback->result(operation());
    }
  } catch (...) {
    callback->exception(std::current_exception());
  }
}
} // namespace

void UcacheControlHandler::async_eb_registerServer(
    apache::thrift::HandlerCallbackPtr<int64_t> callback,
    int32_t port) {
  respond(std::move(callback), [&] { return registerServer(port); });
}
void UcacheControlHandler::async_eb_reportServerWarmup(
    apache::thrift::HandlerCallbackPtr<void> callback,
    int64_t id,
    int64_t memory) {
  respond(std::move(callback), [&] { reportServerWarmup(id, memory); });
}
void UcacheControlHandler::async_eb_reportServerReady(
    apache::thrift::HandlerCallbackPtr<void> callback,
    int64_t id,
    int64_t keyMin,
    int64_t keys) {
  respond(std::move(callback), [&] { reportServerReady(id, keyMin, keys); });
}
void UcacheControlHandler::async_eb_connectToServer(
    apache::thrift::HandlerCallbackPtr<ServerAssignment> callback,
    const std::string& token,
    int32_t preferredPort) {
  respond(std::move(callback), [&] {
    ServerAssignment result;
    connectToServer(result, token, preferredPort);
    return result;
  });
}
void UcacheControlHandler::async_eb_isPartyReady(
    apache::thrift::HandlerCallbackPtr<bool> callback) {
  respond(std::move(callback), [&] { return isPartyReady(); });
}
void UcacheControlHandler::async_eb_getKeyRange(
    apache::thrift::HandlerCallbackPtr<KeyRange> callback,
    int64_t client,
    double ratio) {
  respond(std::move(callback), [&] {
    KeyRange result;
    getKeyRange(result, client, ratio);
    return result;
  });
}
void UcacheControlHandler::async_eb_getObjectSizeDist(
    apache::thrift::HandlerCallbackPtr<std::string> callback,
    int64_t client) {
  respond(std::move(callback), [&] {
    std::string result;
    getObjectSizeDist(result, client);
    return result;
  });
}
void UcacheControlHandler::async_eb_reportServerHealth(
    apache::thrift::HandlerCallbackPtr<void> callback,
    int64_t id,
    double cpu,
    int64_t rss) {
  respond(std::move(callback), [&] { reportServerHealth(id, cpu, rss); });
}
void UcacheControlHandler::async_eb_getStatus(
    apache::thrift::HandlerCallbackPtr<std::vector<ServerStatus>> callback) {
  respond(std::move(callback), [&] {
    std::vector<ServerStatus> result;
    getStatus(result);
    return result;
  });
}

} // namespace facebook::ucachebench
