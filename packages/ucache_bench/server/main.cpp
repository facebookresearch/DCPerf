/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#include <folly/ScopeGuard.h>
#include <folly/init/Init.h>
#include <folly/io/async/EventBase.h>
#include <folly/io/async/EventBaseManager.h>
#include <folly/logging/Init.h>
#include <folly/portability/GFlags.h>
#include <signal.h>
#include <sys/resource.h>
#include <unistd.h>
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <fstream>
#include <memory>
#include <random>
#include <thread>

#include <thrift/lib/cpp2/server/ThriftServer.h>

#include "UcacheBenchAdminServer.h"
#include "UcacheBenchOnRequest.h"
#include "UcacheBenchRpcServer.h"
#include "UcacheBenchServer.h"
#include "UcacheBenchServiceInterceptor.h"
#include "UcacheControlHandler.h"
#ifdef OSS_BUILD
#include "../protocol/ControlClient.h"
#include "UcacheBenchServerOnRequestThrift.h"
#else
#include "cea/chips/benchpress/packages/ucache_bench/protocol/ControlClient.h"
#include "cea/chips/benchpress/packages/ucache_bench/protocol/gen/UcacheBenchServerOnRequestThrift.h"
#endif

DECLARE_bool(enable_fibers);

DEFINE_uint32(
    measurement_coordinator_port,
    0,
    "Supervisor measurement barrier port");
DEFINE_uint32(port, 11212, "Port to listen on");
DEFINE_bool(control_plane_only, false, "Run the Thrift control plane only");
DEFINE_string(control_plane_host, "localhost", "Control-plane hostname");
DEFINE_uint32(
    control_plane_port,
    0,
    "Thrift control-plane port (0 = disabled)");
DEFINE_uint32(control_plane_servers, 1, "Expected server instances");
DEFINE_string(control_server_hostname, "", "Hostname returned to clients");
DEFINE_uint32(control_admin_port_offset, 1, "Admin port minus data port");
DEFINE_string(distribution_config, "", "Object-size distribution JSON");
DEFINE_uint32(population_workers, 16, "Parallel cache population workers");
DEFINE_double(
    population_fill_fraction,
    .99,
    "Slab budget fraction for population");

// Admin server flags for multi-client coordination
DEFINE_int32(
    admin_port,
    -1,
    "Admin port for multi-client coordination (-1 = auto, uses port+1 when num_clients > 0; 0 = disabled)");
DEFINE_uint32(
    num_clients,
    0,
    "Number of clients expected to connect (enables admin server when > 0)");
DEFINE_uint32(
    timeout_seconds,
    600,
    "Timeout in seconds for waiting for clients (0 = no timeout)");
DEFINE_uint32(
    process_ramp_seconds,
    0,
    "Spread coordinated client-process traffic starts over this many seconds. "
    "Requires multi-client admin protocol v2; 0 preserves the legacy protocol.");
DEFINE_uint32(
    full_load_stabilization_seconds,
    0,
    "Keep full mixed traffic running for this many seconds after process ramp "
    "before measurement (minimum 10-second delivery guard).");
DEFINE_double(
    calibration_target_cpu,
    0,
    "CPU target in the selected scope (0 disables calibration)");
DEFINE_double(
    cpu_acceptance_target_cpu,
    0,
    "Measurement CPU lower bound (both bounds 0 use calibration target)");
DEFINE_double(
    cpu_acceptance_max_cpu,
    0,
    "Measurement CPU upper bound (0 uses lower bound plus 0.02)");
DEFINE_bool(
    cpu_acceptance_required,
    true,
    "Require measurement CPU within the acceptance band; disable for fixed QPS");
DEFINE_bool(
    calibration_host_cpu,
    false,
    "Target whole-host busy CPU including IRQs");
DEFINE_uint32(
    calibration_cpu_count,
    1,
    "Visible logical CPUs for process CPU normalization");
DEFINE_uint64(
    calibration_initial_qps,
    1,
    "Initial logical QPS per client process");
DEFINE_uint32(
    calibration_interval_seconds,
    60,
    "Seconds per calibration sample");
DEFINE_uint32(calibration_max_steps, 10, "Maximum calibration samples");
DEFINE_double(
    max_protocol_error_rate,
    0.002,
    "Maximum total error fraction of attempted arrivals in [0, 1]");
DEFINE_string(runtime_client_plan, "", "Encoded runtime client configuration");
DEFINE_bool(verbose, false, "Enable verbose logging");
DEFINE_uint32(
    stats_interval_seconds,
    10,
    "Periodic stats reporting interval in seconds during warmup/benchmark (0 = disable)");

// CacheLib configuration flags
DEFINE_uint64(
    memory_mb,
    1024,
    "Memory size in MB for DRAM cache (always used)");
DEFINE_uint32(
    hash_power,
    20,
    "Hash table power for cachelib (number of hash buckets = 2^hash_power)");
DEFINE_string(pool_name, "default", "Pool name for cachelib");

// LRU rebalancing configuration
DEFINE_uint32(
    lru_rebalance_interval_sec,
    0,
    "LRU rebalance interval in seconds (0 = disabled)");
DEFINE_uint32(
    lru_rebalancing_hits_min_age_sec,
    0,
    "Minimum LRU tail age in seconds to reduce slabs");
DEFINE_uint32(
    lru_rebalancing_hits_max_age_sec,
    0,
    "Maximum LRU tail age in seconds to increase slabs");
DEFINE_bool(
    lru_hits_victim_by_free_mem,
    false,
    "Use free memory for LRU rebalancing victim selection");

// Hash table lock configuration
DEFINE_uint32(
    hashtable_lock_power,
    20,
    "Hash table lock power (number of locks = 2^lock_power)");

// CacheLib allocator settings
DEFINE_uint64(
    cachelib_num_shards,
    0,
    "Number of CacheLib shards (0 = use default)");
DEFINE_uint32(min_alloc_size, 64, "Minimum allocation size in bytes");

// Dictionary ZSTD reply compression
DEFINE_uint32(
    zstd_compress_pct,
    0,
    "Percent of cache hits whose value is compressed with a dictionary ZSTD "
    "codec, mirroring the mcrouter CompressionCodecMap production installs. "
    "0 = disabled.");
DEFINE_int32(zstd_level, 1, "ZSTD compression level for reply compression");
DEFINE_uint64(
    zstd_dict_size,
    65536,
    "Size in bytes of the synthesized ZSTD compression dictionary");

// MM2Q (LRU container) settings
DEFINE_uint32(
    mm_lru_refresh_time,
    60,
    "Seconds an item may go without an LRU promotion before the next hit "
    "attempts one. Uniform random keys over a large keyspace exceed this gap "
    "on nearly every hit, so every hit contends the per-pool MM mutex.");
DEFINE_double(
    mm_lru_refresh_ratio,
    0.0,
    "If > 0, derive the LRU refresh time from tail age instead of using "
    "--mm_lru_refresh_time.");
DEFINE_bool(
    mm_try_lock_update,
    true,
    "Make LRU promotion best-effort: a hit that cannot take the MM mutex "
    "skips the promotion instead of blocking on it.");
DEFINE_bool(mm_update_on_read, true, "Promote in the MM container on reads");
DEFINE_bool(mm_update_on_write, false, "Promote in the MM container on writes");

// Per-request CPU overhead simulation
DEFINE_uint32(
    cpu_overhead_level,
    0,
    "Per-request CPU overhead simulation level to match production ucache. "
    "0=disabled, 1=light (ACL hash + timestamps ~3%), "
    "2=medium (+ CacheTable + serialization ~5%), "
    "3=heavy (+ identity verification + sampling ~8%)");

// CacheTable-style bucket locking
DEFINE_uint32(
    bucket_lock_power,
    0,
    "Enable CacheTable-style fiber-aware RW bucket locks. "
    "Number of locks = 2^bucket_lock_power. Production default is 20 (1M locks). "
    "0 = disabled.");

// Configurable per-request CPU work
// Off by default: the busy-work loop is a register-only spin that stays
// resident in the uop cache, so it inflates IPC, Retiring, op-cache supply and
// instructions/request all at once, which deflates every per-kilo-instruction
// cache metric. Enable it only to hit a CPU-utilization target, accepting that
// the micro-architectural profile stops matching production.
DEFINE_uint32(
    cpu_work_us,
    0,
    "Microseconds of CPU busy-work per request. Simulates aggregate production "
    "overhead. 0 = disabled.");
DEFINE_uint32(
    io_latency_us,
    0,
    "Simulate downstream I/O by yielding the fiber once per request. "
    "Generates fiber context switches matching production's pattern. "
    "Requires --enable_fibers=true. 0 = disabled.");

// Production-like per-request features
DEFINE_bool(
    production_features,
    false,
    "Enable production-like per-request overhead: compound key construction "
    "(McStoredKey), MurmurHash2 key hashing, ACL prefix checks, "
    "stats tracking (12+ atomic increments), timestamp reads, "
    "and overload protection checks. Matches production ucache request path.");

// Navy (NVM/SSD cache) configuration (if navy_cache_size_mb > 0, hybrid mode
// is enabled)
DEFINE_string(
    navy_cache_path,
    "/tmp/ucachebench_ssd",
    "Path for Navy cache files");
DEFINE_uint64(
    navy_cache_size_mb,
    0,
    "Navy cache size in MB (0 = DRAM-only, >0 = hybrid DRAM+Navy mode)");
DEFINE_uint32(navy_block_size, 4096, "Navy block size in bytes");
DEFINE_uint32(
    navy_device_max_write_rate,
    0,
    "Max Navy write rate MB/s (0 = unlimited)");
DEFINE_uint32(navy_region_size_mb, 16, "Navy region size in MB");
DEFINE_uint32(
    navy_clean_regions_pool,
    4,
    "Number of clean regions to maintain");
DEFINE_bool(navy_truncate_file, true, "Truncate Navy cache file on startup");

// Navy advanced configuration flags
DEFINE_uint32(
    navy_reader_threads,
    32,
    "Number of Navy reader threads (default: 32)");
DEFINE_uint32(
    navy_writer_threads,
    32,
    "Number of Navy writer threads (default: 32)");
DEFINE_uint32(
    navy_bighash_size_pct,
    50,
    "Percentage of Navy space for BigHash (small objects), 0 to disable (default: 50)");
DEFINE_uint32(
    navy_bighash_max_item_size,
    2048,
    "Max item size for BigHash in bytes (default: 2048)");
DEFINE_uint32(
    navy_bighash_bucket_size,
    4096,
    "BigHash bucket size in bytes (default: 4096)");
DEFINE_uint32(
    navy_max_concurrent_inserts,
    1000000,
    "Max concurrent Navy inserts (default: 1000000)");
DEFINE_uint32(
    navy_max_parcel_memory_mb,
    256,
    "Max Navy parcel memory in MB (default: 256)");
DEFINE_uint64(
    navy_admission_write_rate_mb,
    0,
    "Navy admission write rate in MB/s (0 = disabled, for device endurance)");
DEFINE_uint32(
    navy_clean_region_threads,
    4,
    "Number of Navy clean region threads (default: 4)");
DEFINE_uint32(
    navy_metadata_size_mb,
    100,
    "Navy metadata size in MB (default: 100)");

using namespace facebook::ucachebench;

namespace {
std::atomic<bool> shutdownRequested{false};
static_assert(std::atomic<bool>::is_always_lock_free);

void signal_handler(int) {
  shutdownRequested.store(true, std::memory_order_relaxed);
}

void setup_signal_handlers() {
  struct sigaction sa{};
  sa.sa_handler = signal_handler;
  sigemptyset(&sa.sa_mask);
  sa.sa_flags = 0;

  if (sigaction(SIGINT, &sa, nullptr) != 0) {
    perror("Failed to set up SIGINT handler");
  }
  if (sigaction(SIGTERM, &sa, nullptr) != 0) {
    perror("Failed to set up SIGTERM handler");
  }
}

int serveControlPlane() {
  if (FLAGS_control_plane_port == 0 || FLAGS_control_plane_port > 65535) {
    throw std::invalid_argument("A valid control-plane port is required");
  }
  auto handler = std::make_shared<UcacheControlHandler>(
      FLAGS_control_plane_servers,
      FLAGS_control_server_hostname,
      ObjectSizeDistribution::load(FLAGS_distribution_config),
      UcacheControlHandler::Clock::now,
      FLAGS_control_admin_port_offset);
  apache::thrift::ThriftServer thrift;
  thrift.setPort(FLAGS_control_plane_port);
  thrift.setNumIOWorkerThreads(1);
  thrift.setNumCPUWorkerThreads(1);
  thrift.setInterface(handler);
  std::atomic<bool> stop{false};
  std::mutex stopMutex;
  std::condition_variable stopCv;
  std::thread watcher([&]() {
    while (!stop.load() && !shutdownRequested.load()) {
      std::unique_lock<std::mutex> lock(stopMutex);
      stopCv.wait_for(lock, std::chrono::milliseconds(100), [&] {
        return stop.load() || shutdownRequested.load();
      });
    }
    if (shutdownRequested.load()) {
      thrift.stop();
    }
  });
  auto guard = folly::makeGuard([&]() {
    stop.store(true);
    stopCv.notify_all();
    watcher.join();
  });
  printf(
      "CONTROL_PLANE_START port=%u expected_servers=%u\n",
      FLAGS_control_plane_port,
      FLAGS_control_plane_servers);
  fflush(stdout);
  thrift.serve();
  return 0;
}

void reportResources(ControlClient& client, int64_t id) {
  struct rusage usage{};
  if (getrusage(RUSAGE_SELF, &usage) != 0) {
    throw std::runtime_error("Cannot read server CPU usage");
  }
  std::ifstream statm("/proc/self/statm");
  uint64_t virtualPages = 0, residentPages = 0;
  statm >> virtualPages >> residentPages;
  const double cpu = usage.ru_utime.tv_sec + usage.ru_stime.tv_sec +
      (usage.ru_utime.tv_usec + usage.ru_stime.tv_usec) / 1e6;
  client.call("reportServerHealth", [&](auto& rpc) {
    rpc.sync_reportServerHealth(id, cpu, residentPages * sysconf(_SC_PAGESIZE));
  });
}

// Create configuration from command-line flags
UcacheBenchConfig createConfigFromFlags() {
  UcacheBenchConfig config;

  // Basic settings
  config.memory_mb = FLAGS_memory_mb;
  config.hash_power = FLAGS_hash_power;
  config.pool_name = FLAGS_pool_name;
  config.verbose = FLAGS_verbose;

  // LRU rebalancing settings
  config.lru_rebalance_interval_sec = FLAGS_lru_rebalance_interval_sec;
  config.lru_rebalancing_hits_min_age_sec =
      FLAGS_lru_rebalancing_hits_min_age_sec;
  config.lru_rebalancing_hits_max_age_sec =
      FLAGS_lru_rebalancing_hits_max_age_sec;
  config.lru_hits_victim_by_free_mem = FLAGS_lru_hits_victim_by_free_mem;

  // Per-request CPU overhead simulation
  config.cpu_overhead_level = FLAGS_cpu_overhead_level;

  // CacheTable-style bucket locking
  config.bucket_lock_power = FLAGS_bucket_lock_power;

  // Configurable per-request CPU work
  config.cpu_work_us = FLAGS_cpu_work_us;
  config.io_latency_us = FLAGS_io_latency_us;
  if (config.io_latency_us == 0) {
    const char* env = std::getenv("IO_LATENCY_US");
    if (env) {
      config.io_latency_us = std::atoi(env);
    }
  }

  config.zstd_compress_pct = FLAGS_zstd_compress_pct;
  config.zstd_level = FLAGS_zstd_level;
  config.zstd_dict_size = FLAGS_zstd_dict_size;

  config.mm_lru_refresh_time = FLAGS_mm_lru_refresh_time;
  config.mm_lru_refresh_ratio = FLAGS_mm_lru_refresh_ratio;
  config.mm_try_lock_update = FLAGS_mm_try_lock_update;
  config.mm_update_on_read = FLAGS_mm_update_on_read;
  config.mm_update_on_write = FLAGS_mm_update_on_write;

  config.fibers_enabled = FLAGS_enable_fibers;

  // Production-like per-request features
  config.production_features_enabled = FLAGS_production_features;

  // Hash table settings
  config.hashtable_lock_power = FLAGS_hashtable_lock_power;

  // CacheLib allocator settings
  config.cachelib_num_shards = FLAGS_cachelib_num_shards;
  config.min_alloc_size = FLAGS_min_alloc_size;

  // Navy settings
  config.navy_cache_path = FLAGS_navy_cache_path;
  config.navy_cache_size_mb = FLAGS_navy_cache_size_mb;
  config.navy_block_size = FLAGS_navy_block_size;
  config.navy_device_max_write_rate = FLAGS_navy_device_max_write_rate;
  config.navy_region_size_mb = FLAGS_navy_region_size_mb;
  config.navy_clean_regions_pool = FLAGS_navy_clean_regions_pool;
  config.navy_truncate_file = FLAGS_navy_truncate_file;
  config.navy_reader_threads = FLAGS_navy_reader_threads;
  config.navy_writer_threads = FLAGS_navy_writer_threads;
  config.navy_bighash_size_pct = FLAGS_navy_bighash_size_pct;
  config.navy_bighash_max_item_size = FLAGS_navy_bighash_max_item_size;
  config.navy_bighash_bucket_size = FLAGS_navy_bighash_bucket_size;
  config.navy_max_concurrent_inserts = FLAGS_navy_max_concurrent_inserts;
  config.navy_max_parcel_memory_mb = FLAGS_navy_max_parcel_memory_mb;
  config.navy_admission_write_rate_mb = FLAGS_navy_admission_write_rate_mb;
  config.navy_clean_region_threads = FLAGS_navy_clean_region_threads;
  config.navy_metadata_size_mb = FLAGS_navy_metadata_size_mb;

  return config;
}

std::unique_ptr<UcacheBenchRpcServer> makeAndStartUcacheBenchRpcServer(
    std::shared_ptr<UcacheBenchServer> server) {
  if (FLAGS_verbose) {
    printf("Server initialized successfully. Starting server...\n");
    server->printStats(); // Print initial cache stats
  }

  auto ucacheBenchRpcServer = std::make_unique<UcacheBenchRpcServer>();

  auto& thriftServer = ucacheBenchRpcServer->addThriftServer();
  thriftServer.setPort(FLAGS_port);

#if FOLLY_HAS_COROUTINES
  // Production installs SAP's authorization handlers as ServiceInterceptors
  // through a ServerModule. Mirror that so the per-request authorization work
  // runs on the real interceptor lifecycle rather than inline in the handler.
  if (FLAGS_production_features) {
    thriftServer.addModule(
        std::make_unique<UcacheBenchServerModule>(server.get()));
  }
#endif

  // Create a map of EventBase to OnRequest handlers (similar to production
  // ucache)
  std::unordered_map<folly::EventBase*, std::shared_ptr<UcacheBenchOnRequest>>
      serverOnRequestMap;

  if (FLAGS_verbose) {
    printf("Thrift server listening on port %u\n", FLAGS_port);
    printf("Press Ctrl+C to shutdown.\n");
  }

  ucacheBenchRpcServer->start(
      [server, &serverOnRequestMap](folly::EventBase& evb) {
        // Thread initialization - create OnRequest handler for this EventBase
        folly::setThreadName("ucachebench_worker");
        auto onRequest = std::make_shared<UcacheBenchOnRequest>(server);
        serverOnRequestMap[&evb] = onRequest;
      },
      []() {
        // Thread cleanup - can be extended as needed
      });

  // Create and set the Thrift handler using the serverOnRequestMap
  auto thriftHandler =
      std::make_shared<UcacheBenchServerOnRequestThrift<UcacheBenchOnRequest>>(
          serverOnRequestMap);
  thriftServer.setInterface(thriftHandler);

  // Now that the interface is set, start serving
  ucacheBenchRpcServer->serve();

  return ucacheBenchRpcServer;
}

} // namespace

int main(int argc, char** argv) {
  const folly::Init init(&argc, &argv, true);

  // Initialize logging with reasonable defaults
  folly::initLogging("INFO");

  setup_signal_handlers();

  // Validate port flags
  if (FLAGS_port > 65535) {
    fprintf(
        stderr, "Error: --port must be less than 65536 (got %u)\n", FLAGS_port);
    return 1;
  }

  if (FLAGS_verbose) {
    printf("Starting UcacheBench server on port %u\n", FLAGS_port);
  }

  // Auto-compute admin_port if num_clients > 0 and admin_port not explicitly
  // set
  int32_t effectiveAdminPort = FLAGS_admin_port;
  if (FLAGS_num_clients > 0 && FLAGS_admin_port == -1) {
    effectiveAdminPort = static_cast<int32_t>(FLAGS_port) + 1;
    printf(
        "[Server] Multi-client mode enabled: admin_port auto-set to %d (port + 1)\n",
        effectiveAdminPort);
  } else if (FLAGS_admin_port == -1) {
    // No multi-client mode, disable admin server
    effectiveAdminPort = 0;
  }

  // Validate admin server flags
  if (effectiveAdminPort > 65535) {
    fprintf(
        stderr,
        "Error: --admin_port must be less than 65536 (got %d)\n",
        effectiveAdminPort);
    return 1;
  }
  if (FLAGS_process_ramp_seconds > 0 && effectiveAdminPort <= 0) {
    fprintf(
        stderr,
        "Error: --process_ramp_seconds requires multi-client admin coordination\n");
    return 1;
  }
  if (!std::isfinite(FLAGS_max_protocol_error_rate) ||
      FLAGS_max_protocol_error_rate < 0 || FLAGS_max_protocol_error_rate > 1) {
    fprintf(stderr, "Error: --max_protocol_error_rate must be in [0, 1]\n");
    return 1;
  }
  if (FLAGS_calibration_target_cpu != 0 &&
      (FLAGS_calibration_target_cpu <= 0 || FLAGS_calibration_target_cpu > 1 ||
       FLAGS_calibration_cpu_count == 0 || FLAGS_calibration_initial_qps == 0 ||
       FLAGS_calibration_interval_seconds < 5 ||
       FLAGS_calibration_max_steps == 0 || FLAGS_process_ramp_seconds == 0)) {
    fprintf(stderr, "Error: invalid runtime calibration settings\n");
    return 1;
  }
  const auto acceptanceTargetCpu =
      FLAGS_cpu_acceptance_target_cpu == 0 && FLAGS_cpu_acceptance_max_cpu == 0
      ? FLAGS_calibration_target_cpu
      : FLAGS_cpu_acceptance_target_cpu;
  const auto acceptanceMaxCpu = FLAGS_cpu_acceptance_max_cpu == 0
      ? std::min(1.0, acceptanceTargetCpu + 0.02)
      : FLAGS_cpu_acceptance_max_cpu;
  if (!std::isfinite(acceptanceTargetCpu) || acceptanceTargetCpu < 0 ||
      !std::isfinite(acceptanceMaxCpu) || acceptanceMaxCpu > 1 ||
      acceptanceMaxCpu < acceptanceTargetCpu ||
      ((acceptanceTargetCpu > 0 || FLAGS_cpu_acceptance_max_cpu > 0) &&
       (FLAGS_calibration_cpu_count == 0 || FLAGS_process_ramp_seconds == 0))) {
    fprintf(stderr, "Error: invalid measurement CPU acceptance settings\n");
    return 1;
  }
  if (FLAGS_full_load_stabilization_seconds > 0 &&
      FLAGS_process_ramp_seconds == 0) {
    fprintf(
        stderr,
        "Error: --full_load_stabilization_seconds requires --process_ramp_seconds\n");
    return 1;
  }
  if (effectiveAdminPort > 0 && FLAGS_num_clients == 0) {
    fprintf(
        stderr,
        "Error: --num_clients is required when --admin_port is specified\n");
    return 1;
  }

  try {
    if (FLAGS_control_plane_only) {
      return serveControlPlane();
    }
    if (FLAGS_control_plane_port > 65535) {
      throw std::invalid_argument("Invalid control-plane port");
    }
    // Create the cache server configuration and instance first
    auto config = createConfigFromFlags();
    auto server = std::make_shared<UcacheBenchServer>(config);
    std::unique_ptr<ControlClient> control;
    int64_t serverId = 0;
    std::atomic<bool> heartbeatStop{false};
    std::mutex heartbeatMutex;
    std::condition_variable heartbeatCv;
    std::atomic<bool> heartbeatFailed{false};
    std::thread heartbeat;
    auto heartbeatGuard = folly::makeGuard([&]() {
      heartbeatStop.store(true);
      heartbeatCv.notify_all();
      if (heartbeat.joinable()) {
        heartbeat.join();
      }
    });
    if (FLAGS_control_plane_port > 0) {
      control = std::make_unique<ControlClient>(
          FLAGS_control_plane_host, FLAGS_control_plane_port);
      serverId = control->call("registerServer", [](auto& rpc) {
        return rpc.sync_registerServer(FLAGS_port);
      });
      control->call("reportServerWarmup", [&](auto& rpc) {
        rpc.sync_reportServerWarmup(serverId, FLAGS_memory_mb * 1024 * 1024);
      });
      heartbeat = std::thread([&]() {
        try {
          ControlClient reporter(
              FLAGS_control_plane_host, FLAGS_control_plane_port);
          while (!heartbeatStop.load() && !shutdownRequested.load()) {
            reportResources(reporter, serverId);
            std::unique_lock<std::mutex> lock(heartbeatMutex);
            heartbeatCv.wait_for(lock, std::chrono::seconds(5), [&] {
              return heartbeatStop.load() || shutdownRequested.load();
            });
          }
        } catch (const std::exception& ex) {
          fprintf(stderr, "Control-plane heartbeat failed: %s\n", ex.what());
          heartbeatFailed.store(true);
          shutdownRequested.store(true);
        }
      });
    }

    if (FLAGS_verbose) {
      printf("UcacheBenchRpcServer starting\n");
    }
    auto ucacheBenchRpcServer = makeAndStartUcacheBenchRpcServer(server);
    if (FLAGS_verbose) {
      printf("UcacheBenchRpcServer started\n");
    }

    // Set up admin server for multi-client coordination if enabled
    std::unique_ptr<UcacheBenchAdminServer> adminServer;
    std::atomic<bool> stopSignalWatcher{false};
    std::thread signalWatcher;
    std::mutex signalMutex;
    std::condition_variable signalCv;
    auto signalWatcherGuard = folly::makeGuard([&]() {
      stopSignalWatcher = true;
      signalCv.notify_all();
      if (signalWatcher.joinable()) {
        signalWatcher.join();
      }
    });
    if (effectiveAdminPort > 0) {
      adminServer = std::make_unique<UcacheBenchAdminServer>(
          static_cast<uint16_t>(effectiveAdminPort),
          FLAGS_num_clients,
          FLAGS_timeout_seconds,
          FLAGS_process_ramp_seconds,
          FLAGS_full_load_stabilization_seconds,
          CalibrationOptions{
              FLAGS_calibration_target_cpu,
              FLAGS_calibration_cpu_count,
              FLAGS_calibration_initial_qps,
              FLAGS_calibration_interval_seconds,
              FLAGS_calibration_max_steps,
              0.01,
              FLAGS_runtime_client_plan,
              FLAGS_calibration_host_cpu,
              FLAGS_max_protocol_error_rate,
              acceptanceTargetCpu,
              FLAGS_cpu_acceptance_required,
              FLAGS_cpu_acceptance_max_cpu,
              static_cast<uint16_t>(FLAGS_measurement_coordinator_port)});

      // Set up phase change callback for metric tracking
      adminServer->setPhaseChangeCallback([server](
                                              UcacheBenchAdminServer::Phase
                                                  phase) {
        switch (phase) {
          case UcacheBenchAdminServer::Phase::WARMUP:
            printf(
                "[Main] Phase changed to WARMUP - starting warmup stats tracking\n");
            server->setTrackingPhase(UcacheBenchServer::TrackingPhase::WARMUP);
            break;
          case UcacheBenchAdminServer::Phase::BENCHMARK:
            server->setTrackingPhase(
                UcacheBenchServer::TrackingPhase::BENCHMARK);
            printf(
                "[Main] Phase changed to BENCHMARK - benchmark stats tracking started\n");
            break;
          case UcacheBenchAdminServer::Phase::PREPARING_MEASUREMENT:
            server->prepareBenchmarkMetrics();
            break;
          case UcacheBenchAdminServer::Phase::MEASUREMENT_COMPLETE:
          case UcacheBenchAdminServer::Phase::PREPARING_RAMP:
          case UcacheBenchAdminServer::Phase::RAMP:
            server->setTrackingPhase(UcacheBenchServer::TrackingPhase::NONE);
            break;
          default:
            break;
        }
      });

      // Set up print results callback
      adminServer->setPrintResultsCallback([&adminServer, server]() {
        auto benchmarkStart = adminServer->getBenchmarkStartTime();
        auto benchmarkEnd = adminServer->getBenchmarkEndTime();
        auto durationMs = std::chrono::duration_cast<std::chrono::milliseconds>(
                              benchmarkEnd - benchmarkStart)
                              .count();
        double durationSec = durationMs / 1000.0;

        // Print results from the cache server
        server->printFinalResults(durationSec);
      });

      signalWatcher = std::thread([&]() {
        std::unique_lock<std::mutex> lock(signalMutex);
        while (!stopSignalWatcher.load() && !shutdownRequested.load()) {
          signalCv.wait_for(lock, std::chrono::milliseconds(10), [&]() {
            return stopSignalWatcher.load() || shutdownRequested.load();
          });
        }
        if (shutdownRequested.load()) {
          adminServer->requestShutdown();
        }
      });
      adminServer->start();

      // Start periodic server-side stats reporting
      server->startPeriodicStats(FLAGS_stats_interval_seconds);
    }

    if (control) {
      const uint64_t keyMin = std::random_device{}() & 0x7fffffff;
      const auto keys = server->populate(
          keyMin,
          ObjectSizeDistribution::load(FLAGS_distribution_config),
          FLAGS_population_workers,
          FLAGS_population_fill_fraction,
          shutdownRequested);
      control->call("reportServerReady", [&](auto& rpc) {
        rpc.sync_reportServerReady(serverId, keyMin, keys);
      });
      printf(
          "SERVER_READY server_id=%ld key_min=%lu num_keys=%lu\n",
          serverId,
          keyMin,
          keys);
      fflush(stdout);
    }

    // If admin server is enabled, wait for it to complete
    // Otherwise, wait for shutdown signal
    bool benchmarkCompleted = true;
    if (adminServer) {
      benchmarkCompleted = adminServer->waitForCompletion();
      if (!benchmarkCompleted) {
        printf("Admin server timed out or failed\n");
      }
      // Stop periodic stats before printing final results
      server->stopPeriodicStats();
      // Stop the admin server
      adminServer->stop();
    } else {
      // Wait for shutdown signal
      folly::EventBase* evb = folly::EventBaseManager::get()->getEventBase();
      while (!shutdownRequested.load()) {
        evb->loopOnce();
      }
    }

    if (FLAGS_verbose) {
      printf("Shutting down server...\n");
    }

    if (FLAGS_verbose) {
      printf("Ensuring UcacheBenchRpcServer has no new connections\n");
    }
    const auto drainStart = std::chrono::steady_clock::now();
    printf("THRIFT_SHUTDOWN_START\n");
    fflush(stdout);
    ucacheBenchRpcServer->ensureAcceptorsShutdown();

    if (FLAGS_verbose) {
      printf("UcacheBenchRpcServer stopping\n");
    }
    ucacheBenchRpcServer->stop();
    ucacheBenchRpcServer.reset();
    printf(
        "THRIFT_SHUTDOWN_COMPLETE duration_seconds=%.6f\n",
        std::chrono::duration<double>(
            std::chrono::steady_clock::now() - drainStart)
            .count());
    fflush(stdout);
    if (FLAGS_verbose) {
      printf("UcacheBenchRpcServer stopped\n");
    }

    return benchmarkCompleted && !heartbeatFailed.load() ? 0 : 1;
  } catch (const std::exception& ex) {
    printf("Server error: %s\n", ex.what());
    return 1;
  }
}
