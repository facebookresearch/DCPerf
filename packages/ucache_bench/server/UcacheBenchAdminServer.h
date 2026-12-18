// (c) Meta Platforms, Inc. and affiliates. Confidential and proprietary.

#pragma once

#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <vector>

namespace facebook::ucachebench {

constexpr uint32_t kMeasurementStartGuardSeconds = 10;

constexpr uint64_t calibrationBarrierTimeoutSeconds(
    uint32_t intervalSeconds,
    uint32_t maxSteps) {
  return (static_cast<uint64_t>(intervalSeconds) + 35) * maxSteps;
}

struct CalibrationOptions {
  double targetCpu{0};
  uint32_t cpuCount{1};
  uint64_t initialQps{1};
  uint32_t intervalSeconds{60};
  uint32_t maxSteps{10};
  double tolerance{0.01};
  std::string clientPlan;
  bool hostCpu{false};
  double maxProtocolErrorRate{0.002};
  double acceptanceTargetCpu{0};
  bool acceptanceRequired{false};
  double acceptanceMaxCpu{0};
  uint16_t measurementCoordinatorPort{0};
};

struct CalibrationHealth {
  uint64_t scheduled{0};
  uint64_t dropped{0};
  uint64_t errors{0};
  uint64_t delivered{0};
  uint64_t sampleTimeNs{0};
};

using CalibrationSnapshot = std::map<int32_t, CalibrationHealth>;

uint64_t calibratedQps(double deliveredQps, double observed, double target);

struct CpuTimes {
  uint64_t total{0};
  uint64_t busy{0};
};

CpuTimes parseCpuTimes(const std::string& line);
uint64_t boundCalibrationQps(
    uint64_t proposed,
    uint64_t failedUpper,
    uint64_t minimum = 1);

struct CalibrationObservation {
  double processCpu{0};
  double hostCpu{0};
  CalibrationHealth health;
  double deliveredQps{0};
};

CalibrationObservation calibrationObservation(
    double processCpu,
    double hostCpu,
    const CalibrationSnapshot& before,
    const CalibrationSnapshot& after);

bool calibrationHealthy(
    const CalibrationObservation& observation,
    double maxProtocolErrorRate = 0.002);

bool calibrationCpuInRange(double cpu, const CalibrationOptions& options);
bool measurementCpuInRange(double cpu, double minCpu, double maxCpu);
bool calibrationTargetReached(
    const CalibrationObservation& previous,
    const CalibrationObservation& current,
    const CalibrationOptions& options);

struct ValidatedCalibrationRate {
  uint64_t qps{0};
  bool targetReached{false};
  bool clientSaturated{false};
};

constexpr uint32_t measurementStartDelaySeconds(
    uint32_t fullLoadStabilizationSeconds) {
  return std::max(kMeasurementStartGuardSeconds, fullLoadStabilizationSeconds);
}

/**
 * Admin server for coordinating multi-client benchmark runs.
 *
 * This server listens on a separate admin port and handles client lifecycle
 * notifications using a simple line-based text protocol. This follows the
 * production ucache pattern of separating admin/control traffic from data
 * traffic.
 *
 * Protocol v1 (process ramp disabled):
 *   REGISTER, WARMUP_DONE <id>, BENCHMARK_DONE <id>
 *   Notifications: ALL_REGISTERED, ALL_WARMUP_DONE, ALL_DONE
 *
 * Protocol v2 (process ramp enabled):
 *   REGISTER 2
 *   WARMUP_DONE <id>
 *   RAMP_READY <id> <duration_seconds> [minimum_qps]
 *   RAMP_STARTED <id>
 *   BENCHMARK_DONE <id>
 *   Notifications: ALL_REGISTERED, PREPARING_RAMP,
 *     RAMP_START <ramp_seconds> <client_count>,
 *     MEASUREMENT_START <unix_time_ns> <duration_seconds>, ALL_DONE
 *
 * V2 keeps traffic running between RAMP_START and MEASUREMENT_START. The
 * notification carries a guarded future timestamp; clients prepare their local
 * steady-clock boundary, and the server resets/enables counters at that exact
 * timestamp. Tracking ends exactly duration_seconds later.
 */
class UcacheBenchAdminServer {
 public:
  /**
   * Benchmark phase state machine.
   */
  enum class Phase {
    WAITING_FOR_CLIENTS = 0,
    WARMUP = 1,
    BENCHMARK = 2,
    FINISHED = 3,
    PREPARING_RAMP = 4,
    RAMP = 5,
    MEASUREMENT_COMPLETE = 6,
    PREPARING_MEASUREMENT = 7,
  };

  /**
   * Callback type for metric tracking phase changes.
   * Called when transitioning to WARMUP and BENCHMARK phases.
   */
  using PhaseChangeCallback = std::function<void(Phase)>;

  /**
   * Callback type for printing final results.
   * Called when all clients have completed the benchmark.
   */
  using PrintResultsCallback = std::function<void()>;

  /**
   * Construct an admin server.
   *
   * @param port Admin port to listen on
   * @param numExpectedClients Number of clients expected to connect
   * @param timeoutSeconds Timeout for waiting for clients (0 = no timeout)
   */
  UcacheBenchAdminServer(
      uint16_t port,
      uint32_t numExpectedClients,
      uint32_t timeoutSeconds,
      uint32_t processRampSeconds = 0,
      uint32_t fullLoadStabilizationSeconds = 0,
      CalibrationOptions calibration = {});

  ~UcacheBenchAdminServer();

  /**
   * Start the admin server.
   * This spawns a background thread to accept connections and handle commands.
   */
  void start();

  /**
   * Stop the admin server.
   * Closes all connections and stops the background thread.
   */
  void stop();

  /**
   * Request shutdown (thread-safe).
   * Can be called from signal handlers to interrupt waitForCompletion().
   */
  void requestShutdown();

  /**
   * Wait for the benchmark to complete.
   * Blocks until all clients finish or timeout occurs.
   *
   * @return true if completed successfully, false if timed out
   */
  bool waitForCompletion();

  /**
   * Get the current benchmark phase.
   */
  Phase getCurrentPhase() const {
    return currentPhase_.load();
  }

  /**
   * Check if all clients have registered.
   */
  bool allClientsRegistered() const;

  /**
   * Check if all clients have completed warmup.
   */
  bool allClientsWarmupDone() const;

  /**
   * Check if all clients have completed benchmark.
   */
  bool allClientsBenchmarkDone() const;

  /**
   * Set callback for phase changes.
   */
  void setPhaseChangeCallback(PhaseChangeCallback callback) {
    std::lock_guard<std::mutex> lock(callbackMutex_);
    phaseChangeCallback_ = std::move(callback);
  }

  /**
   * Set callback for printing results.
   */
  void setPrintResultsCallback(PrintResultsCallback callback) {
    std::lock_guard<std::mutex> lock(callbackMutex_);
    printResultsCallback_ = std::move(callback);
  }

  /**
   * Get timing information.
   */
  std::chrono::steady_clock::time_point getWarmupStartTime() const {
    return warmupStartTime_;
  }
  std::chrono::steady_clock::time_point getBenchmarkStartTime() const {
    return std::chrono::steady_clock::time_point(
        std::chrono::nanoseconds(benchmarkStartNs_.load()));
  }
  std::chrono::steady_clock::time_point getBenchmarkEndTime() const {
    return std::chrono::steady_clock::time_point(
        std::chrono::nanoseconds(benchmarkEndNs_.load()));
  }

 private:
  friend class UcacheBenchAdminServerTestPeer;

  // Server configuration
  uint16_t port_;
  uint32_t numExpectedClients_;
  uint32_t timeoutSeconds_;
  uint32_t processRampSeconds_;
  uint32_t fullLoadStabilizationSeconds_;
  CalibrationOptions calibration_;
  uint32_t calibrationStep_{0};
  std::thread calibrationThread_;
  std::atomic<uint64_t> calibrationMinQps_{1};
  std::mutex calibrationMutex_;
  std::condition_variable calibrationCv_;
  uint32_t calibrationEpoch_{0};
  std::map<int32_t, CalibrationHealth> calibrationHealth_;
  std::atomic<uint32_t> measurementDurationSeconds_{0};

  // Phase tracking
  std::atomic<Phase> currentPhase_{Phase::WAITING_FOR_CLIENTS};

  // Client tracking
  mutable std::mutex clientMutex_;
  std::set<int32_t> registeredClients_;
  std::set<int32_t> warmupCompleteClients_;
  std::set<int32_t> rampReadyClients_;
  std::set<int32_t> rampStartedClients_;
  std::set<int32_t> benchmarkCompleteClients_;
  bool warmupTransitionStarted_{false};
  bool warmupCompletionTransitionStarted_{false};
  bool rampTransitionStarted_{false};
  bool benchmarkTransitionStarted_{false};
  bool finishedTransitionStarted_{false};
  std::atomic<bool> measurementSchedulePublished_{false};
  std::atomic<bool> measurementCompletionStarted_{false};
  std::atomic<bool> measurementComplete_{false};
  std::atomic<bool> measurementCpuPassed_{true};
  int32_t nextClientId_{1};

  // Connected client sockets for broadcasting
  std::mutex socketsMutex_;
  std::vector<int> clientSockets_;

  // Timing
  std::chrono::steady_clock::time_point startTime_;
  std::chrono::steady_clock::time_point warmupStartTime_;
  std::atomic<int64_t> benchmarkStartNs_{0};
  std::atomic<int64_t> benchmarkEndNs_{0};
  std::atomic<int64_t> benchmarkWallStartNs_{0};

  // Callbacks
  mutable std::mutex callbackMutex_;
  PhaseChangeCallback phaseChangeCallback_;
  PrintResultsCallback printResultsCallback_;

  // Server thread
  std::atomic<bool> running_{false};
  std::atomic<bool> shutdownRequested_{false};
  std::thread serverThread_;
  std::thread measurementThread_;
  std::atomic<bool> measurementScheduled_{false};
  std::atomic<int> serverSocket_{-1};

  // Completion signaling
  std::mutex completionMutex_;
  std::condition_variable completionCv_;
  bool completed_{false};
  bool timedOut_{false};

  // Active client thread tracking for safe shutdown
  std::mutex activeThreadsMutex_;
  std::condition_variable activeThreadsCv_;
  uint32_t activeThreadCount_{0};

  // Internal methods
  void serverLoop();
  void handleClient(int clientSocket);
  std::string processCommand(int clientSocket, const std::string& command);
  void broadcast(const std::string& message);

  // Command handlers
  std::string handleRegister(int clientSocket, uint32_t protocolVersion);
  std::string handleWarmupDone(int32_t clientId);
  std::string handleRampReady(
      int32_t clientId,
      uint32_t durationSeconds,
      uint64_t minimumQps);
  std::string handleRampStarted(int32_t clientId);
  std::string handleBenchmarkDone(int32_t clientId);

  // Phase transitions
  void transitionToWarmup();
  void transitionToPreparingRamp();
  void transitionToRamp();
  void transitionToBenchmark();
  void transitionToMeasurementComplete();
  void transitionToFinished();
  void measurementLoop();
  void reportCpuAcceptance(double processCpu, double hostCpu);
  void calibrationLoop();
  bool waitCalibrationSeconds(uint32_t seconds);
  CalibrationObservation observeCalibration(
      uint64_t qps,
      uint32_t settleSeconds);
  void reportCalibrationProgress(
      const char* phase,
      uint64_t qps,
      double processCpu = -1,
      const std::string& reason = {}) const;
  double calibrationCpu(const CalibrationObservation& observation) const;
  void logCalibrationObservation(
      const char* phase,
      uint32_t step,
      uint64_t qps,
      const CalibrationObservation& observation) const;
  ValidatedCalibrationRate validateCalibrationRate(uint64_t qps);
  CalibrationSnapshot sampleCalibrationHealth();
  std::string handleCalibrationHealth(
      int32_t clientId,
      uint32_t epoch,
      CalibrationHealth health);
  void notifyPhaseChange(Phase phase);
};

} // namespace facebook::ucachebench
