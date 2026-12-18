/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#include <gtest/gtest.h>

#include <thread>
#include <vector>

#include <folly/coro/AsyncScope.h>
#include <folly/coro/Baton.h>
#include <folly/coro/BlockingWait.h>
#include <folly/coro/CurrentExecutor.h>
#include <folly/coro/DetachOnCancel.h>
#include <folly/coro/Task.h>
#include <folly/futures/Promise.h>

#include "cea/chips/benchpress/packages/ucache_bench/client/UcacheBenchClient.h"

namespace facebook::ucachebench {
namespace {

folly::coro::Task<void> awaitDetachedFuture(
    folly::SemiFuture<int> future,
    folly::coro::Baton& started,
    std::atomic<bool>& cancelled) {
  started.post();
  try {
    (void)co_await folly::coro::detachOnCancel(std::move(future));
  } catch (const folly::OperationCancelled&) {
    cancelled.store(true, std::memory_order_relaxed);
  }
  co_return;
}

} // namespace

TEST(
    MeasurementBarrierWaitTest,
    FreshProgressAllowsAdditionalCalibrationSteps) {
  const MeasurementBarrierWait::Clock::time_point start{};
  MeasurementBarrierWait wait;
  wait.start(95, 950, start);
  wait.progress(1, start + std::chrono::seconds(90));
  wait.progress(2, start + std::chrono::seconds(180));
  EXPECT_EQ(85, wait.timeoutSeconds(start + std::chrono::seconds(190)));
}

TEST(
    MeasurementBarrierWaitTest,
    DuplicateHeartbeatsDoNotHideStalledCalibration) {
  const MeasurementBarrierWait::Clock::time_point start{};
  MeasurementBarrierWait wait;
  wait.start(95, 950, start);
  wait.progress(1, start + std::chrono::seconds(10));
  wait.progress(1, start + std::chrono::seconds(100));
  EXPECT_THROW(
      wait.timeoutSeconds(start + std::chrono::seconds(105)),
      std::runtime_error);
}

TEST(MeasurementBarrierWaitTest, ProgressCannotExtendTheTotalDeadline) {
  const MeasurementBarrierWait::Clock::time_point start{};
  MeasurementBarrierWait wait;
  wait.start(95, 950, start);
  for (uint64_t version = 1; version <= 10; ++version) {
    wait.progress(version, start + std::chrono::seconds(90 * version));
  }
  EXPECT_EQ(1, wait.timeoutSeconds(start + std::chrono::seconds(949)));
  EXPECT_THROW(
      wait.progress(11, start + std::chrono::seconds(950)), std::runtime_error);
}

TEST(MeasurementBarrierWaitTest, RepeatedWaitMessagesDoNotRestartTheDeadline) {
  const MeasurementBarrierWait::Clock::time_point start{};
  MeasurementBarrierWait wait;
  wait.start(95, 950, start);
  wait.start(95, 950, start + std::chrono::seconds(90));
  EXPECT_THROW(
      wait.timeoutSeconds(start + std::chrono::seconds(95)),
      std::runtime_error);
}

TEST(MeasurementBarrierWaitTest, InvalidOrLateProgressCannotStartAWait) {
  const MeasurementBarrierWait::Clock::time_point start{};
  MeasurementBarrierWait wait;
  EXPECT_THROW(wait.start(0, 950, start), std::invalid_argument);
  EXPECT_THROW(wait.start(95, 94, start), std::invalid_argument);
  EXPECT_THROW(wait.progress(1, start), std::runtime_error);
  wait.start(95, 950, start);
  EXPECT_THROW(
      wait.progress(1, start + std::chrono::seconds(96)), std::runtime_error);
}

TEST(
    UcacheBenchMeasurementWindowTest,
    DistributesProcessStartsDeterministically) {
  EXPECT_EQ(rampCoordinationTimeoutSeconds(0), 180);
  EXPECT_EQ(rampCoordinationTimeoutSeconds(16), 196);
  EXPECT_EQ(rampCoordinationTimeoutSeconds(64), 244);
  EXPECT_EQ(immediateFailureWindow(123).start, 123);
  EXPECT_EQ(immediateFailureWindow(123).end, 123);
  EXPECT_EQ(processRampDelayNs(1, 32, 16), 0);
  EXPECT_EQ(processRampDelayNs(2, 32, 16), 500'000'000);
  EXPECT_EQ(processRampDelayNs(32, 32, 16), 15'500'000'000);
}

TEST(UcacheBenchPacingTest, IdleProxyPicksUpCalibrationIncrease) {
  std::atomic<uint64_t> offeredQps{8};
  uint64_t workerRate = 0;
  folly::coro::blockingWait([&]() -> folly::coro::Task<void> {
    folly::coro::AsyncScope scope;
    folly::coro::Baton idle;
    const auto endTime =
        std::chrono::steady_clock::now() + std::chrono::seconds(10);
    auto worker = [&]() -> folly::coro::Task<void> {
      workerRate = co_await waitForWorkerRate(
          [&]() {
            const auto qps = offeredQps.load(std::memory_order_acquire);
            const auto rate = qps / 16 + (15 < qps % 16 ? 1 : 0);
            if (rate == 0) {
              idle.post();
            }
            return rate;
          },
          [&]() { return endTime; },
          nullptr);
    };
    const auto executor = co_await folly::coro::co_current_executor;
    scope.add(folly::coro::co_withExecutor(executor, worker()));
    co_await idle;
    offeredQps.store(50'000, std::memory_order_release);
    co_await scope.joinAsync();
  }());
  EXPECT_EQ(workerRate, 3125);
}

TEST(UcacheBenchPacingTest, IdleProxyStopsAtMeasurementEnd) {
  const auto endTime = std::chrono::steady_clock::now();
  EXPECT_EQ(
      folly::coro::blockingWait(waitForWorkerRate(
          []() { return uint64_t{0}; }, [&]() { return endTime; }, nullptr)),
      0);
}

TEST(UcacheBenchMeasurementWindowTest, CountsOnlyMeasuredSkippedSequences) {
  EXPECT_EQ(countSequenceIntersection(80, 120, 100, 200), 20);
  EXPECT_EQ(countSequenceIntersection(120, 180, 100, 200), 60);
  EXPECT_EQ(countSequenceIntersection(180, 220, 100, 200), 20);
  EXPECT_EQ(countSequenceIntersection(0, 80, 100, 200), 0);
}

TEST(UcacheBenchMeasurementWindowTest, AlignsOnlySafeFutureWallTimes) {
  EXPECT_EQ(alignWallTimeToSteadyClock(12'000, 10'000, 4'000), 6'000);
  EXPECT_EQ(alignWallTimeToSteadyClock(10'000, 10'000, 4'000), std::nullopt);
  EXPECT_EQ(alignWallTimeToSteadyClock(9'000, 10'000, 4'000), std::nullopt);
  EXPECT_EQ(
      alignWallTimeToSteadyClock(
          std::numeric_limits<int64_t>::max(),
          0,
          std::numeric_limits<int64_t>::max()),
      std::nullopt);
  EXPECT_EQ(checkedMeasurementEndNs(10'000, 240), 240'000'010'000);
  EXPECT_EQ(
      checkedMeasurementEndNs(std::numeric_limits<int64_t>::max(), 1),
      std::nullopt);
}

TEST(UcacheBenchLatencySamplingTest, IsolatesWorkerStateByCacheLine) {
  EXPECT_GE(alignof(WorkerLatencySampler), 64);
}

TEST(UcacheBenchLatencySamplingTest, KeepsLateLowPrioritySamples) {
  std::vector<PrioritizedLatencySample> samples;
  recordPrioritizedLatencySample(samples, 10, 1.0, 2);
  recordPrioritizedLatencySample(samples, 20, 2.0, 2);
  recordPrioritizedLatencySample(samples, 5, 3.0, 2);
  std::sort(samples.begin(), samples.end());

  const std::vector<PrioritizedLatencySample> expected{{5, 3.0}, {10, 1.0}};
  EXPECT_EQ(samples, expected);
}

TEST(UcacheBenchLatencySamplingTest, UsesWorkerSpecificPriorities) {
  EXPECT_NE(latencySamplePriority(256, 0, 1), latencySamplePriority(256, 1, 1));
  EXPECT_NE(latencySamplePriority(256, 0, 1), latencySamplePriority(512, 0, 1));
  EXPECT_EQ(latencySamplePriority(256, 0, 1), latencySamplePriority(256, 0, 1));
}

TEST(UcacheBenchOutstandingTest, ExplicitReleaseReopensCapWithOwnersAlive) {
  auto tracker = std::make_shared<detail::PhysicalOutstandingTracker>();
  auto lease = tracker->tryAcquire(1);
  ASSERT_TRUE(lease.has_value());
  auto senderOwner =
      std::make_shared<detail::PhysicalRequestOwner<int>>(std::move(*lease));
  EXPECT_EQ(tracker->outstanding(), 1);
  EXPECT_FALSE(tracker->tryAcquire(1).has_value());

  auto callbackOwner = senderOwner;
  callbackOwner->physicalLease.release();
  EXPECT_EQ(tracker->outstanding(), 0);

  auto nextLease = tracker->tryAcquire(1);
  ASSERT_TRUE(nextLease.has_value());
  EXPECT_EQ(tracker->outstanding(), 1);

  callbackOwner->physicalLease.release();
  EXPECT_EQ(tracker->outstanding(), 1);
  senderOwner.reset();
  callbackOwner.reset();
  EXPECT_EQ(tracker->outstanding(), 1);

  nextLease->release();
  EXPECT_EQ(tracker->outstanding(), 0);
}

TEST(UcacheBenchOutstandingTest, ConcurrentAdmissionNeverExceedsCap) {
  constexpr uint32_t kLimit = 8;
  constexpr uint32_t kThreadCount = 32;
  constexpr uint32_t kIterations = 10'000;

  auto tracker = std::make_shared<detail::PhysicalOutstandingTracker>();
  std::atomic<bool> start{false};
  std::atomic<bool> exceededCap{false};
  std::vector<std::thread> threads;
  threads.reserve(kThreadCount);

  for (uint32_t thread = 0; thread < kThreadCount; ++thread) {
    threads.emplace_back([&]() {
      while (!start.load(std::memory_order_acquire)) {
        std::this_thread::yield();
      }
      for (uint32_t iteration = 0; iteration < kIterations; ++iteration) {
        auto lease = tracker->tryAcquire(kLimit);
        if (!lease) {
          std::this_thread::yield();
          continue;
        }
        if (tracker->outstanding() > kLimit) {
          exceededCap.store(true, std::memory_order_relaxed);
        }
        if ((iteration & 7) == 0) {
          std::this_thread::yield();
        }
        lease->release();
      }
    });
  }

  start.store(true, std::memory_order_release);
  for (auto& thread : threads) {
    thread.join();
  }

  EXPECT_FALSE(exceededCap.load(std::memory_order_relaxed));
  EXPECT_EQ(tracker->outstanding(), 0);
}

TEST(UcacheBenchOutstandingTest, DestructorReleasesLease) {
  auto tracker = std::make_shared<detail::PhysicalOutstandingTracker>();
  {
    auto lease = tracker->tryAcquire(1);
    ASSERT_TRUE(lease.has_value());
    EXPECT_EQ(tracker->outstanding(), 1);
  }
  EXPECT_EQ(tracker->outstanding(), 0);
}

TEST(UcacheBenchOutstandingTest, CancellationDetachesBeforePhysicalCompletion) {
  auto tracker = std::make_shared<detail::PhysicalOutstandingTracker>();
  auto lease = tracker->tryAcquire(1);
  ASSERT_TRUE(lease.has_value());
  auto requestOwner =
      std::make_shared<detail::PhysicalRequestOwner<int>>(std::move(*lease));
  auto [promise, future] = folly::makePromiseContract<int>();
  std::atomic<bool> cancelled{false};
  std::atomic<bool> callbackRan{false};
  auto callback =
      [p = std::move(promise), requestOwner, &callbackRan](int value) mutable {
        callbackRan.store(true, std::memory_order_relaxed);
        p.setValue(value);
        requestOwner->physicalLease.release();
      };

  folly::coro::blockingWait([&]() -> folly::coro::Task<void> {
    folly::coro::CancellableAsyncScope scope;
    folly::coro::Baton started;
    auto executor = co_await folly::coro::co_current_executor;
    scope.add(
        folly::coro::co_withExecutor(
            executor,
            awaitDetachedFuture(std::move(future), started, cancelled)));

    co_await started;
    co_await scope.cancelAndJoinAsync();
    EXPECT_TRUE(cancelled.load(std::memory_order_relaxed));
    EXPECT_FALSE(callbackRan.load(std::memory_order_relaxed));
    EXPECT_EQ(tracker->outstanding(), 1);
    EXPECT_FALSE(tracker->tryAcquire(1).has_value());

    callback(7);
    EXPECT_TRUE(callbackRan.load(std::memory_order_relaxed));
    EXPECT_EQ(tracker->outstanding(), 0);
  }());
}

TEST(
    UcacheBenchMeasurementWindowTest,
    RefillBehaviorDoesNotDependOnAccounting) {
  EXPECT_TRUE(shouldUsePerRequestTimeout(false));
  EXPECT_FALSE(shouldUsePerRequestTimeout(true));
  EXPECT_TRUE(shouldRefillGetMiss(false, false));
  EXPECT_TRUE(shouldRefillGetMiss(false, true));
  EXPECT_TRUE(shouldRefillGetMiss(true, true));
  EXPECT_FALSE(shouldRefillGetMiss(true, false));
}

TEST(UcacheBenchMeasurementWindowTest, IncludesStartAndExcludesEnd) {
  EXPECT_FALSE(isInMeasurementWindow(99, 100, 340));
  EXPECT_TRUE(isInMeasurementWindow(100, 100, 340));
  EXPECT_TRUE(isInMeasurementWindow(339, 100, 340));
  EXPECT_FALSE(isInMeasurementWindow(340, 100, 340));
}

TEST(UcacheBenchMeasurementWindowTest, HasExactRequestedDuration) {
  constexpr int64_t kStartNs = 7'000'000'000;
  constexpr int64_t kDurationNs = 240'000'000'000;
  constexpr int64_t kEndNs = kStartNs + kDurationNs;

  EXPECT_TRUE(isInMeasurementWindow(kStartNs, kStartNs, kEndNs));
  EXPECT_TRUE(isInMeasurementWindow(kEndNs - 1, kStartNs, kEndNs));
  EXPECT_FALSE(isInMeasurementWindow(kEndNs, kStartNs, kEndNs));
}

} // namespace facebook::ucachebench
