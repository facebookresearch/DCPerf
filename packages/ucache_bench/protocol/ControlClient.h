/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#pragma once

#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <utility>

#include <thrift/lib/cpp/transport/TTransportException.h>

#include <folly/io/async/EventBase.h>
#ifdef OSS_BUILD
#include "UcacheControlAsyncClient.h"
#else
#include "cea/chips/benchpress/packages/ucache_bench/protocol/gen-cpp2/UcacheControlAsyncClient.h"
#endif

namespace facebook::ucachebench {

template <typename Operation, typename Reconnect, typename Sleep>
auto retryControlRpc(
    const char* name,
    Operation operation,
    Reconnect reconnect,
    Sleep sleep) -> decltype(operation()) {
  for (unsigned retry = 0;; ++retry) {
    try {
      reconnect();
      return operation();
    } catch (const apache::thrift::transport::TTransportException& error) {
      if (retry == 5) {
        throw;
      }
      const auto delay = std::chrono::seconds(std::min(1u << retry, 10u));
      fprintf(
          stderr,
          "CONTROL_RPC_RETRY method=%s retry=%u delay_seconds=%ld error=%s\n",
          name,
          retry + 1,
          delay.count(),
          error.what());
      sleep(delay);
    }
  }
}

class ControlClient {
 public:
  ControlClient(const std::string& host, uint16_t port);

  template <typename Operation>
  auto call(const char* name, Operation operation) -> decltype(operation(
      std::declval<apache::thrift::Client<UcacheControl>&>())) {
    bool reconnect = false;
    return retryControlRpc(
        name,
        [&]() { return operation(*client_); },
        [&]() {
          if (!client_ || reconnect) {
            connect();
          }
          reconnect = true;
        },
        [](auto delay) {
          std::mutex mutex;
          std::condition_variable cv;
          std::unique_lock<std::mutex> lock(mutex);
          cv.wait_for(lock, delay);
        });
  }

 private:
  void connect();
  std::string host_;
  uint16_t port_;
  folly::EventBase eventBase_;
  std::unique_ptr<apache::thrift::Client<UcacheControl>> client_;
};

} // namespace facebook::ucachebench
