// Copyright (c) Meta Platforms, Inc. and affiliates.
//
// This source code is licensed under the MIT license found in the
// LICENSE file in the root directory of this source tree.

#pragma once

#include <algorithm>
#include <cassert>
#include <chrono>
#include <cstddef>
#include <mutex>

#include <folly/Synchronized.h>

namespace ranking {

class IdleKeepalivePolicy {
 public:
  using Clock = std::chrono::steady_clock;
  enum class Reason { Idle, RecentActivity, RealRequest, KeepalivePending };
  struct Decision {
    bool send;
    std::chrono::milliseconds delay;
    Reason reason;
  };

  IdleKeepalivePolicy(
      std::chrono::milliseconds interval, Clock::time_point now)
      : interval_(interval), state_(State{now}) {}

  void requestStarted(Clock::time_point now) {
    auto state = state_.lock();
    ++state->requestsInFlight;
    state->lastActivity = std::max(state->lastActivity, now);
  }

  void requestFinished(Clock::time_point now) {
    auto state = state_.lock();
    assert(state->requestsInFlight > 0);
    --state->requestsInFlight;
    state->lastActivity = std::max(state->lastActivity, now);
  }

  void keepaliveFinished(Clock::time_point now) {
    auto state = state_.lock();
    state->keepaliveInFlight = false;
    state->lastActivity = std::max(state->lastActivity, now);
  }

  Decision onTimer(Clock::time_point now) {
    auto state = state_.lock();
    if (state->requestsInFlight > 0) {
      return {false, interval_, Reason::RealRequest};
    }
    if (state->keepaliveInFlight) {
      return {false, interval_, Reason::KeepalivePending};
    }
    const auto deadline = state->lastActivity + interval_;
    if (now < deadline) {
      return {
          false,
          std::chrono::ceil<std::chrono::milliseconds>(deadline - now),
          Reason::RecentActivity};
    }
    state->keepaliveInFlight = true;
    return {true, interval_, Reason::Idle};
  }

 private:
  struct State {
    Clock::time_point lastActivity;
    size_t requestsInFlight{0};
    bool keepaliveInFlight{false};
  };

  const std::chrono::milliseconds interval_;
  folly::Synchronized<State, std::mutex> state_;
};

} // namespace ranking
