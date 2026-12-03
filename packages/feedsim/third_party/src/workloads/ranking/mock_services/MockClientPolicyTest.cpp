// Copyright (c) Meta Platforms, Inc. and affiliates.
//
// This source code is licensed under the MIT license found in the
// LICENSE file in the root directory of this source tree.

#include <chrono>

#include <folly/portability/GTest.h>

#include "MockClientPolicy.h"

namespace ranking {
namespace {

using namespace std::chrono_literals;
using Clock = IdleKeepalivePolicy::Clock;

TEST(IdleKeepalive, WaitsForInitialIdleDeadline) {
  const Clock::time_point start{};
  IdleKeepalivePolicy policy(200ms, start);
  auto decision = policy.onTimer(start + 199ms);
  EXPECT_FALSE(decision.send);
  EXPECT_EQ(decision.delay, 1ms);
  EXPECT_TRUE(policy.onTimer(start + 200ms).send);
}

TEST(IdleKeepalive, SuppressesWhileAnyRealRequestIsOutstanding) {
  const Clock::time_point start{};
  IdleKeepalivePolicy policy(200ms, start);
  policy.requestStarted(start + 10ms);
  policy.requestStarted(start + 20ms);
  policy.requestFinished(start + 30ms);
  EXPECT_FALSE(policy.onTimer(start + 2s).send);
  policy.requestFinished(start + 3s);
  EXPECT_FALSE(policy.onTimer(start + 3199ms).send);
  EXPECT_TRUE(policy.onTimer(start + 3200ms).send);
}

TEST(IdleKeepalive, RecentCompletionPostponesAnAlreadyArmedTimer) {
  const Clock::time_point start{};
  IdleKeepalivePolicy policy(200ms, start);
  policy.requestStarted(start + 150ms);
  policy.requestFinished(start + 190ms);
  auto decision = policy.onTimer(start + 200ms);
  EXPECT_FALSE(decision.send);
  EXPECT_EQ(decision.delay, 190ms);
  EXPECT_TRUE(policy.onTimer(start + 390ms).send);
}

TEST(IdleKeepalive, AllowsOnlyOneKeepaliveUntilItsCompletion) {
  const Clock::time_point start{};
  IdleKeepalivePolicy policy(200ms, start);
  EXPECT_TRUE(policy.onTimer(start + 200ms).send);
  EXPECT_FALSE(policy.onTimer(start + 1s).send);
  policy.keepaliveFinished(start + 1100ms);
  EXPECT_FALSE(policy.onTimer(start + 1299ms).send);
  EXPECT_TRUE(policy.onTimer(start + 1300ms).send);
}

TEST(IdleKeepalive, LateBookkeepingCannotMoveActivityBackwards) {
  const Clock::time_point start{};
  IdleKeepalivePolicy policy(200ms, start);
  policy.requestStarted(start + 190ms);
  policy.requestStarted(start + 180ms);
  policy.requestFinished(start + 195ms);
  policy.requestFinished(start + 185ms);
  auto decision = policy.onTimer(start + 200ms);
  EXPECT_FALSE(decision.send);
  EXPECT_EQ(decision.delay, 195ms);
}

} // namespace
} // namespace ranking
