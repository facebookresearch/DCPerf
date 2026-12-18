// (c) Meta Platforms, Inc. and affiliates. Confidential and proprietary.

#include <gtest/gtest.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <future>
#include <limits>
#include <mutex>

#include "cea/chips/benchpress/packages/ucache_bench/server/UcacheBenchAdminServer.h"

namespace facebook::ucachebench {

TEST(UcacheBenchAdminServerTest, BarrierBudgetTracksCalibrationSettings) {
  EXPECT_EQ(950, calibrationBarrierTimeoutSeconds(60, 10));
  EXPECT_EQ(390, calibrationBarrierTimeoutSeconds(30, 6));
}

class UcacheBenchAdminServerTestPeer {
 public:
  static std::string command(
      UcacheBenchAdminServer& server,
      const std::string& command) {
    return server.processCommand(-1, command);
  }

  static void startMeasurementLoop(UcacheBenchAdminServer& server) {
    server.startTime_ = std::chrono::steady_clock::now();
    server.running_ = true;
    server.measurementThread_ =
        std::thread([&server]() { server.measurementLoop(); });
  }

  static bool running(const UcacheBenchAdminServer& server) {
    return server.running_.load();
  }

  static bool hasThreads(UcacheBenchAdminServer& server) {
    std::lock_guard<std::mutex> lock(server.calibrationMutex_);
    return server.serverThread_.joinable() ||
        server.measurementThread_.joinable() ||
        server.calibrationThread_.joinable();
  }

  static void startCalibrationWait(
      UcacheBenchAdminServer& server,
      std::promise<void>& entered) {
    server.running_ = true;
    server.calibrationThread_ = std::thread([&]() {
      std::unique_lock<std::mutex> lock(server.calibrationMutex_);
      entered.set_value();
      server.calibrationCv_.wait_for(lock, std::chrono::seconds(900), [&]() {
        return !server.running_.load();
      });
    });
  }

  static uint64_t minimumQps(const UcacheBenchAdminServer& server) {
    return server.calibrationMinQps_.load();
  }

  static bool runMaxOnlyMeasurement(UcacheBenchAdminServer& server) {
    server.running_ = true;
    server.measurementScheduled_ = true;
    const auto now = std::chrono::steady_clock::now().time_since_epoch();
    server.benchmarkStartNs_ =
        std::chrono::duration_cast<std::chrono::nanoseconds>(now).count();
    server.benchmarkEndNs_ = server.benchmarkStartNs_.load();
    server.measurementLoop();
    return server.measurementCpuPassed_.load();
  }

  static int64_t benchmarkStartNs(const UcacheBenchAdminServer& server) {
    return server.benchmarkStartNs_.load();
  }

  static void scheduleMeasurement(UcacheBenchAdminServer& server) {
    server.transitionToBenchmark();
  }

  static CalibrationHealth calibrationHealth(
      const UcacheBenchAdminServer& server,
      int32_t clientId) {
    return server.calibrationHealth_.at(clientId);
  }

  static bool completedWithCpu(
      UcacheBenchAdminServer& server,
      double processCpu,
      double hostCpu) {
    server.reportCpuAcceptance(processCpu, hostCpu);
    server.completed_ = true;
    return server.waitForCompletion();
  }
};

TEST(UcacheBenchAdminServerTest, CalibrationBoundsRateChanges) {
  EXPECT_EQ(calibratedQps(1000, 0.3, 0.6), 1500);
  EXPECT_EQ(calibratedQps(1000, 0.9, 0.6), 670);
  EXPECT_EQ(calibratedQps(1000, 0.6, 0.6), 1000);
}

TEST(UcacheBenchAdminServerTest, CalibrationDampsCorrectionsNearTarget) {
  EXPECT_EQ(calibratedQps(1000, 0.55, 0.605), 1049);
  EXPECT_EQ(calibratedQps(1000, 0.65, 0.605), 965);
  EXPECT_EQ(calibratedQps(1000, 0.605, 0.605), 1000);
}

TEST(UcacheBenchAdminServerTest, CalibrationUsesDeliveredRate) {
  EXPECT_EQ(calibratedQps(800, 0.605, 0.605), 800);
  EXPECT_THROW(calibratedQps(0, 0.605, 0.605), std::runtime_error);
  EXPECT_THROW(
      calibratedQps(std::numeric_limits<double>::quiet_NaN(), 0.605, 0.605),
      std::runtime_error);
}

TEST(UcacheBenchAdminServerTest, CalibrationMeasuresRepliesPerClientInterval) {
  const CalibrationSnapshot before{
      {1, {100, 1, 3, 100, 5000000000}}, {2, {500, 2, 4, 500, 20000000000}}};
  const CalibrationSnapshot after{
      {1, {2400, 101, 5, 2100, 9000000000}},
      {2, {2600, 202, 7, 2000, 25000000000}}};
  const auto observation = calibrationObservation(0.2, 0.55, before, after);
  EXPECT_DOUBLE_EQ(observation.deliveredQps, 500 + 300);
  EXPECT_EQ(observation.health.delivered, 3500);
  EXPECT_EQ(observation.health.scheduled, 4400);
  EXPECT_EQ(observation.health.dropped, 300);
  EXPECT_EQ(observation.health.errors, 5);
}

TEST(UcacheBenchAdminServerTest, CalibrationRejectsMissingSnapshots) {
  const CalibrationSnapshot before{{1, {100, 0, 0, 100, 1000000000}}};
  const CalibrationSnapshot after{{2, {200, 0, 0, 200, 2000000000}}};
  EXPECT_THROW(
      calibrationObservation(0.2, 0.55, before, after), std::runtime_error);
  EXPECT_THROW(
      calibrationObservation(0.2, 0.55, before, {}), std::runtime_error);
  EXPECT_THROW(calibrationObservation(0.2, 0.55, {}, {}), std::runtime_error);
}

TEST(UcacheBenchAdminServerTest, CalibrationRejectsInvalidSnapshotDeltas) {
  const CalibrationSnapshot before{{1, {100, 0, 0, 100, 1000000000}}};
  CalibrationSnapshot after{{1, {200, 0, 0, 200, 1000000000}}};
  EXPECT_THROW(
      calibrationObservation(0.2, 0.55, before, after), std::runtime_error);
  after.at(1).sampleTimeNs = 2000000000;
  after.at(1).delivered = 99;
  EXPECT_THROW(
      calibrationObservation(0.2, 0.55, before, after), std::runtime_error);
  after.at(1).delivered = 200;
  after.at(1).scheduled = 99;
  EXPECT_THROW(
      calibrationObservation(0.2, 0.55, before, after), std::runtime_error);
}

TEST(UcacheBenchAdminServerTest, CalibrationRequiresPositiveDeliveredQps) {
  CalibrationObservation observation{0.2, 0.605, {1000, 0, 0}};
  EXPECT_FALSE(calibrationHealthy(observation));
  observation.deliveredQps = 1000;
  EXPECT_TRUE(calibrationHealthy(observation));
  observation.deliveredQps = std::numeric_limits<double>::quiet_NaN();
  EXPECT_FALSE(calibrationHealthy(observation));
}

TEST(UcacheBenchAdminServerTest, CalibrationProtocolIncludesDeliveredSnapshot) {
  UcacheBenchAdminServer server(0, 1, 30);
  using Peer = UcacheBenchAdminServerTestPeer;
  EXPECT_EQ(Peer::command(server, "REGISTER"), "OK 1");
  EXPECT_EQ(
      Peer::command(server, "CALIBRATION_HEALTH 1 0 100 5 2 90 1000000000"),
      "OK");
  const auto snapshot = Peer::calibrationHealth(server, 1);
  EXPECT_EQ(snapshot.delivered, 90);
  EXPECT_EQ(snapshot.sampleTimeNs, 1000000000);
  EXPECT_EQ(
      Peer::command(server, "CALIBRATION_HEALTH 1 0 100 5 2"),
      "ERROR Invalid calibration health");
  EXPECT_EQ(
      Peer::command(server, "CALIBRATION_HEALTH 1 0 100 5 2 90 0"),
      "ERROR Invalid calibration health");
}

TEST(UcacheBenchAdminServerTest, CalibrationRequiresTwoHealthyInBandSamples) {
  CalibrationOptions options;
  options.targetCpu = 0.6;
  options.hostCpu = true;
  CalibrationObservation previous{0.4, 0.6, {1000000, 0, 0}, 1000};
  CalibrationObservation current{0.4, 0.61, {1000000, 0, 0}, 1000};
  EXPECT_TRUE(calibrationTargetReached(previous, current, options));
  current.hostCpu = 0.5999;
  EXPECT_FALSE(calibrationTargetReached(previous, current, options));
  current.hostCpu = 0.6101;
  EXPECT_FALSE(calibrationTargetReached(previous, current, options));
  current.hostCpu = 0.605;
  previous.hostCpu = 0.58;
  EXPECT_FALSE(calibrationTargetReached(previous, current, options));
  previous.hostCpu = 0.605;
  previous.health.errors = 2001;
  EXPECT_FALSE(calibrationTargetReached(previous, current, options));
  previous.health.errors = 2000;
  EXPECT_TRUE(calibrationTargetReached(previous, current, options));
  EXPECT_FALSE(calibrationTargetReached({}, current, options));
}

TEST(
    UcacheBenchAdminServerTest,
    MeasurementAllowsOvershootWithoutWiderCalibration) {
  CalibrationOptions options;
  options.targetCpu = 0.495;
  EXPECT_TRUE(measurementCpuInRange(0.515, 0.49, 0.52));
  EXPECT_FALSE(calibrationCpuInRange(0.515, options));
  EXPECT_TRUE(measurementCpuInRange(0.49, 0.49, 0.52));
  EXPECT_TRUE(measurementCpuInRange(0.52, 0.49, 0.52));
  EXPECT_FALSE(measurementCpuInRange(0.4899, 0.49, 0.52));
  EXPECT_FALSE(measurementCpuInRange(0.5201, 0.49, 0.52));
  EXPECT_TRUE(calibrationCpuInRange(0.495, options));
  EXPECT_TRUE(calibrationCpuInRange(0.505, options));
  EXPECT_FALSE(calibrationCpuInRange(0.4949, options));
  EXPECT_FALSE(calibrationCpuInRange(0.5051, options));
  EXPECT_FALSE(measurementCpuInRange(
      std::numeric_limits<double>::quiet_NaN(), 0.49, 0.52));
  EXPECT_FALSE(measurementCpuInRange(0.5, 0.52, 0.49));
  EXPECT_FALSE(measurementCpuInRange(0.5, 0.49, 1.01));
  EXPECT_FALSE(measurementCpuInRange(
      0.5, 0.49, std::numeric_limits<double>::infinity()));
}

TEST(UcacheBenchAdminServerTest, MeasurementCpuGateUsesSelectedScope) {
  CalibrationOptions options;
  options.acceptanceTargetCpu = 0.6;
  options.acceptanceRequired = true;
  options.hostCpu = true;
  UcacheBenchAdminServer host(0, 1, 0, 16, 60, options);
  EXPECT_TRUE(
      UcacheBenchAdminServerTestPeer::completedWithCpu(host, 0.4, 0.615));
  options.hostCpu = false;
  UcacheBenchAdminServer process(0, 1, 0, 16, 60, options);
  EXPECT_FALSE(
      UcacheBenchAdminServerTestPeer::completedWithCpu(process, 0.4, 0.615));
  options.acceptanceTargetCpu = 0.49;
  options.acceptanceMaxCpu = 0.52;
  UcacheBenchAdminServer newProcess(0, 1, 0, 16, 60, options);
  EXPECT_TRUE(
      UcacheBenchAdminServerTestPeer::completedWithCpu(newProcess, 0.51, 0.65));
}

TEST(UcacheBenchAdminServerTest, MeasurementCpuFailureRejectsCompletedRun) {
  CalibrationOptions options;
  options.acceptanceTargetCpu = 0.6;
  options.acceptanceRequired = true;
  for (const double cpu :
       {0.5999, 0.6201, std::numeric_limits<double>::quiet_NaN()}) {
    UcacheBenchAdminServer server(0, 1, 0, 16, 60, options);
    EXPECT_FALSE(
        UcacheBenchAdminServerTestPeer::completedWithCpu(server, cpu, cpu));
  }
}

TEST(UcacheBenchAdminServerTest, FixedRateDoesNotRequireCpuTarget) {
  CalibrationOptions options;
  options.acceptanceTargetCpu = 0.6;
  options.acceptanceRequired = false;
  UcacheBenchAdminServer server(0, 1, 0, 16, 60, options);
  EXPECT_TRUE(
      UcacheBenchAdminServerTestPeer::completedWithCpu(server, 0.2, 0.3));
}

TEST(UcacheBenchAdminServerTest, CalibrationRejectsHealthyUndershoot) {
  CalibrationOptions options;
  options.targetCpu = 0.6;
  const CalibrationObservation previous{0.4, 0.57803, {1000000, 0, 0}, 1000};
  const CalibrationObservation current{0.4, 0.58009, {1000000, 0, 0}, 1000};
  EXPECT_TRUE(calibrationHealthy(previous));
  EXPECT_TRUE(calibrationHealthy(current));
  EXPECT_FALSE(calibrationTargetReached(previous, current, options));
  EXPECT_FALSE(
      calibrationCpuInRange(std::numeric_limits<double>::quiet_NaN(), options));
}

TEST(UcacheBenchAdminServerTest, CalibrationUsesSelectedCpuScope) {
  CalibrationOptions options;
  options.targetCpu = 0.8;
  options.hostCpu = false;
  const CalibrationObservation previous{0.8, 0.9, {1000000, 0, 0}, 1000};
  const CalibrationObservation current{0.81, 0.9, {1000000, 0, 0}, 1000};
  EXPECT_TRUE(calibrationTargetReached(previous, current, options));
  options.hostCpu = true;
  EXPECT_FALSE(calibrationTargetReached(previous, current, options));
}

TEST(UcacheBenchAdminServerTest, CalibratedMeasurementUsesOnlyDeliveryGuard) {
  CalibrationOptions options;
  options.targetCpu = 0.6;
  UcacheBenchAdminServer server(0, 1, 30, 16, 60, options);
  const auto before = std::chrono::steady_clock::now();
  UcacheBenchAdminServerTestPeer::scheduleMeasurement(server);
  const auto after = std::chrono::steady_clock::now();
  const auto start = std::chrono::steady_clock::time_point(
      std::chrono::nanoseconds(
          UcacheBenchAdminServerTestPeer::benchmarkStartNs(server)));
  EXPECT_GE(start, before + std::chrono::seconds(10));
  EXPECT_LE(start, after + std::chrono::seconds(10));
}

TEST(UcacheBenchAdminServerTest, CalibrationAcceptsErrorBudgetBoundary) {
  CalibrationObservation observation;
  observation.deliveredQps = 1000;
  observation.health = {1000000, 0, 2000};
  EXPECT_TRUE(calibrationHealthy(observation));
  observation.health.errors = 2001;
  EXPECT_FALSE(calibrationHealthy(observation));
  observation.health = {240662263, 0, 36};
  EXPECT_TRUE(calibrationHealthy(observation));
}

TEST(UcacheBenchAdminServerTest, PacingDropsAreDiagnostic) {
  CalibrationObservation observation;
  observation.deliveredQps = 1000;
  observation.health = {1000000, 500000, 1000};
  EXPECT_TRUE(calibrationHealthy(observation));
  observation.health.errors = 1001;
  EXPECT_FALSE(calibrationHealthy(observation));
  observation.health = {1000, 1000, 0};
  EXPECT_FALSE(calibrationHealthy(observation));
  observation.health = {1000, 1001, 0};
  EXPECT_FALSE(calibrationHealthy(observation));
  observation.health = {};
  EXPECT_FALSE(calibrationHealthy(observation));
}

TEST(UcacheBenchAdminServerTest, CalibrationHonorsCustomErrorBudget) {
  CalibrationObservation observation;
  observation.deliveredQps = 1000;
  observation.health = {1000000, 500000, 5000};
  EXPECT_TRUE(calibrationHealthy(observation, 0.01));
  EXPECT_FALSE(calibrationHealthy(observation));
  observation.health.errors = 5001;
  EXPECT_FALSE(calibrationHealthy(observation, 0.01));
  observation.health = {100, 0, 29};
  EXPECT_TRUE(calibrationHealthy(observation, 0.29));
  observation.health.errors = 30;
  EXPECT_FALSE(calibrationHealthy(observation, 0.29));
}

TEST(UcacheBenchAdminServerTest, CalibrationHonorsZeroErrorBudget) {
  CalibrationObservation observation;
  observation.deliveredQps = 1000;
  observation.health = {1000000, 0, 1};
  EXPECT_FALSE(calibrationHealthy(observation, 0));
  observation.health.errors = 0;
  EXPECT_TRUE(calibrationHealthy(observation, 0));
  observation.health = {1000, 0, 1000};
  EXPECT_TRUE(calibrationHealthy(observation, 1));
  observation.health.dropped = 1000;
  EXPECT_FALSE(calibrationHealthy(observation, 1));
}

TEST(UcacheBenchAdminServerTest, CalibrationRejectsInvalidErrorBudget) {
  CalibrationObservation observation;
  observation.deliveredQps = 1000;
  observation.health = {1000, 0, 0};
  EXPECT_FALSE(calibrationHealthy(observation, -0.1));
  EXPECT_FALSE(calibrationHealthy(observation, 1.1));
  EXPECT_FALSE(calibrationHealthy(
      observation, std::numeric_limits<double>::quiet_NaN()));
  EXPECT_FALSE(
      calibrationHealthy(observation, std::numeric_limits<double>::infinity()));
}

TEST(UcacheBenchAdminServerTest, RateFloorPreservesEveryClientsProxies) {
  UcacheBenchAdminServer server(0, 2, 30, 16);
  using Peer = UcacheBenchAdminServerTestPeer;
  EXPECT_EQ(Peer::command(server, "REGISTER 2"), "OK 1");
  EXPECT_EQ(Peer::command(server, "REGISTER 2"), "OK 2");
  EXPECT_EQ(Peer::command(server, "WARMUP_DONE 1"), "OK");
  EXPECT_EQ(Peer::command(server, "WARMUP_DONE 2"), "OK");
  EXPECT_EQ(Peer::command(server, "RAMP_READY 1 240 16"), "OK");
  EXPECT_EQ(Peer::command(server, "RAMP_READY 2 240 32"), "OK");
  EXPECT_EQ(32, Peer::minimumQps(server));
  EXPECT_EQ(32, boundCalibrationQps(15, 18, Peer::minimumQps(server)));
  EXPECT_EQ(40, boundCalibrationQps(40, 0, Peer::minimumQps(server)));
}

TEST(UcacheBenchAdminServerTest, MaxOnlyMeasurementGateRejectsUnavailableCpu) {
  CalibrationOptions options;
  options.acceptanceMaxCpu = 0.5;
  options.acceptanceRequired = true;
  options.cpuCount = 0;
  UcacheBenchAdminServer server(0, 1, 0, 16, 0, options);
  EXPECT_FALSE(UcacheBenchAdminServerTestPeer::runMaxOnlyMeasurement(server));
}

TEST(UcacheBenchAdminServerTest, StopWakesLongCalibrationWaitAndJoinsIt) {
  UcacheBenchAdminServer server(0, 1, 0, 16);
  std::promise<void> entered;
  auto ready = entered.get_future();
  UcacheBenchAdminServerTestPeer::startCalibrationWait(server, entered);
  ASSERT_EQ(ready.wait_for(std::chrono::seconds(5)), std::future_status::ready);
  const auto start = std::chrono::steady_clock::now();
  server.stop();
  EXPECT_LT(std::chrono::steady_clock::now() - start, std::chrono::seconds(2));
  EXPECT_FALSE(UcacheBenchAdminServerTestPeer::hasThreads(server));
}

TEST(
    UcacheBenchAdminServerTest,
    LastRampReportCannotStartCalibrationAfterStop) {
  CalibrationOptions options;
  options.targetCpu = 0.5;
  UcacheBenchAdminServer server(0, 1, 30, 16, 10, options);
  using Peer = UcacheBenchAdminServerTestPeer;
  Peer::startMeasurementLoop(server);
  EXPECT_EQ(Peer::command(server, "REGISTER 2"), "OK 1");
  EXPECT_EQ(Peer::command(server, "WARMUP_DONE 1"), "OK");
  EXPECT_EQ(Peer::command(server, "RAMP_READY 1 240"), "OK");
  server.stop();
  EXPECT_EQ(Peer::command(server, "RAMP_STARTED 1"), "OK");
  EXPECT_FALSE(Peer::hasThreads(server));
}

TEST(UcacheBenchAdminServerTest, RemembersFailedRateUpperBound) {
  EXPECT_EQ(boundCalibrationQps(3000, 2000), 1900);
  EXPECT_EQ(boundCalibrationQps(1500, 2000), 1500);
  EXPECT_EQ(boundCalibrationQps(3000, 0), 3000);
}

TEST(UcacheBenchAdminServerTest, HostCpuIncludesInterruptsAndExcludesWait) {
  const auto times = parseCpuTimes("cpu 100 0 20 200 10 5 15 0 99 99");
  EXPECT_EQ(times.total, 350);
  EXPECT_EQ(times.busy, 140);
  EXPECT_THROW(parseCpuTimes("cpu 100 0"), std::runtime_error);
}

TEST(UcacheBenchAdminServerTest, ExposesRuntimePlanWithoutRegisteringClient) {
  CalibrationOptions options;
  options.clientPlan = "encoded-plan";
  UcacheBenchAdminServer server(0, 2, 30, 16, 10, options);
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "CONFIG"),
      "CONFIG encoded-plan");
  EXPECT_EQ(
      server.getCurrentPhase(),
      UcacheBenchAdminServer::Phase::WAITING_FOR_CLIENTS);
  EXPECT_FALSE(server.allClientsRegistered());
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(
          server, "CALIBRATION_HEALTH 1 1 10 0 0 10 1000000000"),
      "ERROR Unknown client_id");
}

TEST(
    UcacheBenchAdminServerTest,
    CalibrationDefersMeasurementAfterWarmupAndRamp) {
  CalibrationOptions options;
  options.targetCpu = 0.6;
  options.initialQps = 1000;
  UcacheBenchAdminServer server(0, 1, 30, 16, 10, options);
  UcacheBenchAdminServerTestPeer::startMeasurementLoop(server);
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "REGISTER 2"), "OK 1");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "WARMUP_DONE 1"), "OK");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "RAMP_READY 1 1"), "OK");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "RAMP_STARTED 1"), "OK");
  EXPECT_EQ(server.getCurrentPhase(), UcacheBenchAdminServer::Phase::RAMP);
  EXPECT_EQ(UcacheBenchAdminServerTestPeer::benchmarkStartNs(server), 0);
  server.stop();
}

TEST(UcacheBenchAdminServerTest, RejectsProtocolMismatch) {
  UcacheBenchAdminServer rampServer(0, 1, 0, 16);
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(rampServer, "REGISTER"),
      "ERROR process ramp requires protocol v2");

  UcacheBenchAdminServer legacyServer(0, 1, 0);
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(legacyServer, "REGISTER 2"),
      "ERROR protocol v2 requires process ramp");
}

TEST(UcacheBenchAdminServerTest, CoordinatesRampAndDefersMeasurement) {
  UcacheBenchAdminServer server(0, 2, 30, 16, 11);
  UcacheBenchAdminServerTestPeer::startMeasurementLoop(server);
  std::mutex callbackMutex;
  std::condition_variable callbackCv;
  bool benchmarkCallback{false};
  bool prepareCallback{false};
  UcacheBenchAdminServer::Phase phaseSeenByCallback{};
  int64_t callbackTimeNs{0};
  std::mutex completionGateMutex;
  std::condition_variable completionGateCv;
  bool completionCallbackEntered{false};
  bool allowCompletionCallback{false};
  std::atomic<bool> resultsPrinted{false};
  server.setPhaseChangeCallback([&](UcacheBenchAdminServer::Phase phase) {
    if (phase == UcacheBenchAdminServer::Phase::PREPARING_MEASUREMENT) {
      prepareCallback = true;
      return;
    }
    if (phase == UcacheBenchAdminServer::Phase::MEASUREMENT_COMPLETE) {
      std::unique_lock<std::mutex> lock(completionGateMutex);
      completionCallbackEntered = true;
      completionGateCv.notify_one();
      completionGateCv.wait(lock, [&]() { return allowCompletionCallback; });
      return;
    }
    if (phase != UcacheBenchAdminServer::Phase::BENCHMARK) {
      return;
    }
    std::lock_guard<std::mutex> lock(callbackMutex);
    benchmarkCallback = true;
    phaseSeenByCallback = server.getCurrentPhase();
    callbackTimeNs = std::chrono::duration_cast<std::chrono::nanoseconds>(
                         std::chrono::steady_clock::now().time_since_epoch())
                         .count();
    callbackCv.notify_one();
  });
  server.setPrintResultsCallback([&]() { resultsPrinted = true; });

  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "REGISTER 2"), "OK 1");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "REGISTER 2"), "OK 2");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "WARMUP_DONE 1"), "OK");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "WARMUP_DONE 2"), "OK");
  EXPECT_EQ(
      server.getCurrentPhase(), UcacheBenchAdminServer::Phase::PREPARING_RAMP);
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "BENCHMARK_DONE 1"),
      "ERROR Measurement is not scheduled");

  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "RAMP_READY 1 1"), "OK");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "RAMP_READY 2 2"),
      "ERROR duration_seconds mismatch");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "RAMP_READY 2 1"), "OK");
  EXPECT_EQ(server.getCurrentPhase(), UcacheBenchAdminServer::Phase::RAMP);

  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "RAMP_STARTED 1"), "OK");
  const int64_t scheduleRequestNs =
      std::chrono::duration_cast<std::chrono::nanoseconds>(
          std::chrono::steady_clock::now().time_since_epoch())
          .count();
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "RAMP_STARTED 2"), "OK");
  EXPECT_TRUE(prepareCallback);
  EXPECT_EQ(server.getCurrentPhase(), UcacheBenchAdminServer::Phase::RAMP);
  EXPECT_GE(
      UcacheBenchAdminServerTestPeer::benchmarkStartNs(server) -
          scheduleRequestNs,
      std::chrono::duration_cast<std::chrono::nanoseconds>(
          std::chrono::milliseconds(10000))
          .count());
  EXPECT_LE(
      UcacheBenchAdminServerTestPeer::benchmarkStartNs(server) -
          scheduleRequestNs,
      std::chrono::duration_cast<std::chrono::nanoseconds>(
          std::chrono::milliseconds(12000))
          .count());

  // Early completion is retained and completed only after the measurement end.
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "BENCHMARK_DONE 1"),
      "OK");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "BENCHMARK_DONE 2"),
      "OK");

  {
    std::unique_lock<std::mutex> lock(callbackMutex);
    EXPECT_TRUE(callbackCv.wait_for(
        lock, std::chrono::seconds(12), [&]() { return benchmarkCallback; }));
  }
  EXPECT_GE(
      callbackTimeNs, UcacheBenchAdminServerTestPeer::benchmarkStartNs(server));
  EXPECT_LE(
      callbackTimeNs - UcacheBenchAdminServerTestPeer::benchmarkStartNs(server),
      std::chrono::duration_cast<std::chrono::nanoseconds>(
          std::chrono::milliseconds(1000))
          .count());
  EXPECT_EQ(phaseSeenByCallback, UcacheBenchAdminServer::Phase::RAMP);
  EXPECT_EQ(
      std::chrono::duration_cast<std::chrono::seconds>(
          server.getBenchmarkEndTime() - server.getBenchmarkStartTime())
          .count(),
      1);

  {
    std::unique_lock<std::mutex> lock(completionGateMutex);
    EXPECT_TRUE(
        completionGateCv.wait_for(lock, std::chrono::seconds(15), [&]() {
          return completionCallbackEntered;
        }));
    EXPECT_EQ(
        server.getCurrentPhase(), UcacheBenchAdminServer::Phase::BENCHMARK);
    EXPECT_FALSE(resultsPrinted.load());
    allowCompletionCallback = true;
  }
  completionGateCv.notify_one();

  EXPECT_TRUE(server.waitForCompletion());
  EXPECT_TRUE(resultsPrinted.load());
  EXPECT_EQ(server.getCurrentPhase(), UcacheBenchAdminServer::Phase::FINISHED);
  server.stop();
}

TEST(UcacheBenchAdminServerTest, ImmediateStartStopDoesNotLeaveAcceptBlocked) {
  UcacheBenchAdminServer server(0, 1, 0, 16);

  const auto start = std::chrono::steady_clock::now();
  server.start();
  server.stop();

  EXPECT_LT(std::chrono::steady_clock::now() - start, std::chrono::seconds(1));
}

TEST(UcacheBenchAdminServerTest, ShutdownBeforeStartRemainsLatched) {
  UcacheBenchAdminServer server(0, 1, 0, 16);

  server.requestShutdown();
  server.start();

  EXPECT_FALSE(UcacheBenchAdminServerTestPeer::running(server));
  EXPECT_FALSE(UcacheBenchAdminServerTestPeer::hasThreads(server));
}

TEST(UcacheBenchAdminServerTest, SignalSafeShutdownCannotLoseInitialWakeup) {
  UcacheBenchAdminServer server(0, 1, 0, 16);
  UcacheBenchAdminServerTestPeer::startMeasurementLoop(server);

  const auto start = std::chrono::steady_clock::now();
  server.requestShutdown();
  server.stop();

  EXPECT_LT(std::chrono::steady_clock::now() - start, std::chrono::seconds(1));
}

TEST(UcacheBenchAdminServerTest, ZeroRampPreservesLegacyTransition) {
  UcacheBenchAdminServer server(0, 1, 0);

  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "REGISTER"), "OK 1");
  EXPECT_EQ(
      UcacheBenchAdminServerTestPeer::command(server, "WARMUP_DONE 1"), "OK");
  EXPECT_EQ(server.getCurrentPhase(), UcacheBenchAdminServer::Phase::BENCHMARK);
}

} // namespace facebook::ucachebench
