/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#include "UcacheBenchServer.h"

#include <folly/BenchmarkUtil.h>
#include <folly/hash/Checksum.h>
#include <folly/hash/Hash.h>
#include <folly/io/IOBuf.h>
#include <folly/portability/GFlags.h>
#include <time.h>
#include <chrono>
#include <stdexcept>

#ifdef OSS_BUILD
#include "../protocol/Workload.h"
#else
#include "cea/chips/benchpress/packages/ucache_bench/protocol/Workload.h"
#endif

#include <folly/fibers/Baton.h>
#include <folly/fibers/FiberManager.h>
#include "cachelib/allocator/CacheAllocator.h"
#include "cachelib/allocator/HitsPerSlabStrategy.h"
#include "cachelib/allocator/LruTailAgeStrategy.h"

using namespace facebook::ucachebench;

namespace facebook {
namespace ucachebench {

UcacheBenchServer::UcacheBenchServer(const UcacheBenchConfig& config)
    : config_(config) {
  setupCacheLib();
  initZstdDictionary();

  // Initialize CacheTable-style bucket locks if enabled
  if (config_.bucket_lock_power > 0) {
    bucketLocks_ = std::make_unique<BucketLocks>(
        config_.bucket_lock_power,
        std::make_shared<facebook::cachelib::MurmurHash2>());
    if (config_.verbose) {
      printf(
          "Bucket locking enabled: 2^%u = %u locks (fiber-aware RW mutex)\n",
          config_.bucket_lock_power,
          1u << config_.bucket_lock_power);
    }
  }

  // Initialize production-like ACL prefix table
  // Simulates production's granular ACL prefix categories.
  // Production has ~100-500 ACL categories with prefix matching.
  if (config_.production_features_enabled) {
    for (uint64_t i = 0; i < 256; ++i) {
      aclPrefixTable_[i] = static_cast<uint32_t>(i % 8); // 8 ACL categories
    }
    initMockIdentityAttributes();
    if (config_.verbose) {
      printf(
          "Production features enabled: key construction, stats tracking, "
          "ACL checks, auth serialization, overload protection\n");
    }
  }
}

UcacheBenchServer::~UcacheBenchServer() {
  stopPeriodicStats();
}

uint64_t UcacheBenchServer::populate(
    uint64_t keyMin,
    const ObjectSizeDistribution& distribution,
    uint32_t workers,
    double fillFraction,
    const std::atomic<bool>& cancelled) {
  if (workers == 0 || !std::isfinite(fillFraction) || fillFraction <= 0 ||
      fillFraction > 1 || config_.navy_cache_size_mb != 0) {
    throw std::invalid_argument("Invalid DRAM population configuration");
  }
  const auto started = std::chrono::steady_clock::now();
  const auto poolSize = cache_->getPoolStats(poolId_).poolUsableSize;
  const auto& classes = cache_->getPool(poolId_).getAllocSizes();
  PopulationPlan plan(
      std::vector<uint32_t>(classes.begin(), classes.end()),
      facebook::cachelib::Slab::kSize,
      static_cast<uint64_t>(poolSize * fillFraction));
  const auto key = numberedKey(keyMin, distribution.keySize);
  const auto keyOverhead = CacheAllocator::Item::getRequiredSize(key, 0);
  for (uint64_t id = keyMin; !cancelled.load(); ++id) {
    if (!plan.add(keyOverhead + distribution.sizeForKey(id))) {
      break;
    }
    if (plan.keys() % 10'000'000 == 0) {
      printf("SERVER_POPULATION_PLANNING keys=%lu\n", plan.keys());
      fflush(stdout);
    }
  }
  if (cancelled.load() || plan.keys() == 0) {
    throw std::runtime_error("Server population cancelled or empty");
  }
  const auto planned = std::chrono::steady_clock::now();
  std::atomic<uint64_t> next{0};
  std::atomic<uint64_t> completed{0};
  std::atomic<bool> failed{false};
  std::exception_ptr error;
  std::mutex errorMutex;
  std::vector<std::thread> threads;
  threads.reserve(workers);
  for (uint32_t worker = 0; worker < workers; ++worker) {
    threads.emplace_back([&, worker]() {
      try {
        const auto value =
            makeCompressibleValue(65000, workloadHash(keyMin + worker));
        while (!cancelled.load() && !failed.load()) {
          constexpr uint64_t batchSize = 4096;
          const uint64_t begin = next.fetch_add(batchSize);
          if (begin >= plan.keys()) {
            break;
          }
          const uint64_t end = std::min(begin + batchSize, plan.keys());
          for (uint64_t offset = begin; offset < end; ++offset) {
            const auto id = keyMin + offset;
            const auto itemKey = numberedKey(id, distribution.keySize);
            const auto size = distribution.sizeForKey(id);
            auto item = cache_->allocate(poolId_, itemKey, size);
            if (!item) {
              throw std::runtime_error("Allocation failed during population");
            }
            const auto valueOffset =
                workloadHash(id + 1) % (value.size() - size + 1);
            std::copy_n(
                value.data() + valueOffset, size, item->getMemoryAs<char>());
            cache_->insertOrReplace(item);
          }
          completed.fetch_add(end - begin);
        }
      } catch (...) {
        std::lock_guard<std::mutex> lock(errorMutex);
        if (!error) {
          error = std::current_exception();
        }
        failed.store(true);
      }
    });
  }
  for (auto& thread : threads) {
    thread.join();
  }
  if (error) {
    std::rethrow_exception(error);
  }
  const auto stats = cache_->getPoolStats(poolId_);
  if (cancelled.load() || completed.load() != plan.keys() ||
      stats.numItems() != plan.keys() || stats.numEvictions() != 0) {
    throw std::runtime_error("Population did not preserve the resident range");
  }
  const double planningSeconds =
      std::chrono::duration<double>(planned - started).count();
  const double seconds =
      std::chrono::duration<double>(std::chrono::steady_clock::now() - started)
          .count();
  printf(
      "SERVER_POPULATION_RESULT key_min=%lu num_keys=%lu memory_bytes=%lu "
      "free_bytes=%lu evictions=%lu planning_seconds=%.3f total_seconds=%.3f\n",
      keyMin,
      plan.keys(),
      poolSize,
      stats.freeMemoryBytes(),
      stats.numEvictions(),
      planningSeconds,
      seconds);
  fflush(stdout);
  return plan.keys();
}

void UcacheBenchServer::setupCacheLib() {
  // CacheLib always requires DRAM cache initialization
  // Navy (NVM/SSD cache) is optionally enabled based on navy_cache_size_mb
  bool enableNvm = (config_.navy_cache_size_mb > 0);

  CacheAllocator::Config cacheConfig;

  // Set memory size (L1 DRAM cache)
  cacheConfig.setCacheSize(config_.memory_mb * 1024 * 1024);

  // Configure allocator settings
  // hash_power: Number of hash buckets = 2^hash_power
  // lock_power: Number of locks = 2^lock_power
  cacheConfig.setAccessConfig(
      {config_.hash_power, config_.hashtable_lock_power});

  // Configure number of CacheLib shards if specified
  if (config_.cachelib_num_shards > 0) {
    cacheConfig.setNumShards(config_.cachelib_num_shards);
  }

  // Generate alloc sizes (factor 1.25, min allocation size)
  // This provides a good distribution of allocation classes for cache items
  // Max alloc size increased to 64KB to support production traffic distribution
  cacheConfig.setDefaultAllocSizes(
      facebook::cachelib::util::generateAllocSizes(
          1.25 /* alloc factor */,
          65536 /* max alloc size (64KB) */,
          config_.min_alloc_size /* min alloc size */));

  // Configure LRU rebalancing if enabled
  if (config_.lru_rebalance_interval_sec > 0) {
    std::shared_ptr<facebook::cachelib::RebalanceStrategy> rebalanceStrategy;

    if (!enableNvm &&
        config_.lru_rebalance_metric ==
            UcacheBenchConfig::LruRebalanceMetric::FAIR) {
      // DRAM-only mode: Use LruTailAgeStrategy (FAIR) to balance large/small
      // item eviction. This is the production ucache OCI setting for DRAM-only
      // deployments. The FAIR strategy ensures that allocation classes with
      // different item sizes have similar tail ages, preventing one size class
      // from dominating eviction.
      facebook::cachelib::LruTailAgeStrategy::Config fairConfig;
      fairConfig.minSlabs = config_.lru_rebalancing_min_slabs;
      fairConfig.tailAgeDifferenceRatio = config_.lru_rebalancing_fair_ratio;
      fairConfig.minTailAgeDifference = config_.lru_rebalancing_fair_min_diff;
      rebalanceStrategy =
          std::make_shared<facebook::cachelib::LruTailAgeStrategy>(fairConfig);

      if (config_.verbose) {
        printf(
            "  LRU rebalancing strategy: FAIR (LruTailAgeStrategy)\n"
            "    minSlabs=%u, tailAgeDifferenceRatio=%.2f, minTailAgeDifference=%u\n",
            config_.lru_rebalancing_min_slabs,
            config_.lru_rebalancing_fair_ratio,
            config_.lru_rebalancing_fair_min_diff);
      }
    } else {
      // Hybrid mode (NVM enabled) or HITS metric: Use HitsPerSlabStrategy
      // This is the production ucache setting when NVM is enabled.
      facebook::cachelib::HitsPerSlabStrategy::Config hitsConfig;
      hitsConfig.minSlabs = config_.lru_rebalancing_min_slabs;
      hitsConfig.minLruTailAge = config_.lru_rebalancing_hits_min_age_sec;
      hitsConfig.maxLruTailAge = config_.lru_rebalancing_hits_max_age_sec;
      rebalanceStrategy =
          std::make_shared<facebook::cachelib::HitsPerSlabStrategy>(hitsConfig);

      if (config_.verbose) {
        printf(
            "  LRU rebalancing strategy: HITS (HitsPerSlabStrategy)\n"
            "    minSlabs=%u, minLruTailAge=%u, maxLruTailAge=%u\n",
            config_.lru_rebalancing_min_slabs,
            config_.lru_rebalancing_hits_min_age_sec,
            config_.lru_rebalancing_hits_max_age_sec);
      }
    }
    cacheConfig.enablePoolRebalancing(
        rebalanceStrategy,
        std::chrono::seconds(config_.lru_rebalance_interval_sec));
  }

  if (config_.verbose) {
    printf("CacheLib configuration:\n");
    printf(
        "  hash_power=%u, lock_power=%u\n",
        config_.hash_power,
        config_.hashtable_lock_power);
    if (config_.lru_rebalance_interval_sec > 0) {
      printf(
          "  lru_rebalance_interval=%us, hits_min_age=%us, hits_max_age=%us\n",
          config_.lru_rebalance_interval_sec,
          config_.lru_rebalancing_hits_min_age_sec,
          config_.lru_rebalancing_hits_max_age_sec);
    }
    if (config_.cachelib_num_shards > 0) {
      printf("  cachelib_num_shards=%lu\n", config_.cachelib_num_shards);
    }

    if (enableNvm) {
      printf(
          "Initializing CacheLib in HYBRID mode with %luMB RAM + %luMB Navy\n",
          config_.memory_mb,
          config_.navy_cache_size_mb);
    } else {
      printf(
          "Initializing CacheLib with %luMB DRAM memory\n", config_.memory_mb);
    }
  }

  // Optionally configure Navy (NVM/SSD cache) if navy_cache_size_mb > 0
  if (enableNvm) {
    CacheAllocator::NvmCacheConfig nvmConfig;

    // Set Navy reader/writer threads (similar to production ucache)
    nvmConfig.navyConfig.setReaderAndWriterThreads(
        config_.navy_reader_threads, config_.navy_writer_threads);

    // Set Navy request ordering shards
    nvmConfig.navyConfig.setNavyReqOrderingShards(10);

    // Set max concurrent inserts
    nvmConfig.navyConfig.setMaxConcurrentInserts(
        config_.navy_max_concurrent_inserts);

    // Set max parcel memory
    nvmConfig.navyConfig.setMaxParcelMemoryMB(
        config_.navy_max_parcel_memory_mb);

    // Configure BigHash for small objects (similar to production)
    if (config_.navy_bighash_size_pct > 0) {
      nvmConfig.navyConfig.bigHash()
          .setSizePctAndMaxItemSize(
              config_.navy_bighash_size_pct, config_.navy_bighash_max_item_size)
          .setBucketSize(config_.navy_bighash_bucket_size);
    }

    // Set block size
    nvmConfig.navyConfig.setBlockSize(config_.navy_block_size);

    // Set metadata size
    nvmConfig.navyConfig.setDeviceMetadataSize(
        config_.navy_metadata_size_mb * 1024 * 1024);

    // Enable admission policy if configured (for SSD endurance)
    if (config_.navy_admission_write_rate_mb > 0) {
      nvmConfig.navyConfig.enableDynamicRandomAdmPolicy()
          .setAdmWriteRate(config_.navy_admission_write_rate_mb * 1024 * 1024)
          .setMaxWriteRate(
              config_.navy_admission_write_rate_mb * 1024 * 1024 * 2);
    }

    // Configure BlockCache regions (for larger objects)
    nvmConfig.navyConfig.blockCache()
        .setRegionSize(config_.navy_region_size_mb * 1024 * 1024)
        .setCleanRegions(
            config_.navy_clean_regions_pool, config_.navy_clean_region_threads);

    // Set device max write size
    if (config_.navy_device_max_write_rate > 0) {
      nvmConfig.navyConfig.setDeviceMaxWriteSize(
          config_.navy_device_max_write_rate * 1024 * 1024);
    }

    // Configure the Navy file/device
    nvmConfig.navyConfig.setSimpleFile(
        config_.navy_cache_path,
        config_.navy_cache_size_mb * 1024 * 1024,
        config_.navy_truncate_file);

    // Enable NvmCache in the config
    cacheConfig.enableNvmCache(nvmConfig);

    if (config_.verbose) {
      printf("  Navy cache path: %s\n", config_.navy_cache_path.c_str());
      printf(
          "  Navy threads: %u readers, %u writers\n",
          config_.navy_reader_threads,
          config_.navy_writer_threads);
      printf(
          "  BigHash: %u%% of space, max item size %uB\n",
          config_.navy_bighash_size_pct,
          config_.navy_bighash_max_item_size);
      printf(
          "  BlockCache: %uMB regions, %u clean regions\n",
          config_.navy_region_size_mb,
          config_.navy_clean_regions_pool);
    }
  }

  cache_ = std::make_unique<CacheAllocator>(std::move(cacheConfig));

  // Create default pool using actual usable memory after CacheLib overhead
  // (hash table, slab headers, Navy metadata, etc.)
  size_t usableMemory = cache_->getCacheMemoryStats().ramCacheSize;

  if (config_.verbose) {
    printf(
        "Usable memory after CacheLib overhead: %zu bytes (%.2f MB)\n",
        usableMemory,
        usableMemory / (1024.0 * 1024.0));
  }

  CacheAllocator::MMConfig mmConfig;
  mmConfig.lruRefreshTime = config_.mm_lru_refresh_time;
  mmConfig.lruRefreshRatio = config_.mm_lru_refresh_ratio;
  mmConfig.tryLockUpdate = config_.mm_try_lock_update;
  mmConfig.updateOnRead = config_.mm_update_on_read;
  mmConfig.updateOnWrite = config_.mm_update_on_write;

  poolId_ = cache_->addPool(
      config_.pool_name, usableMemory, /*allocSizes=*/{}, mmConfig);

  if (config_.verbose) {
    printf(
        "Hybrid cache initialized successfully with pool: %s\n"
        "  MM2Q: lruRefreshTime=%us, lruRefreshRatio=%.2f, tryLockUpdate=%d, "
        "updateOnRead=%d, updateOnWrite=%d\n",
        config_.pool_name.c_str(),
        config_.mm_lru_refresh_time,
        config_.mm_lru_refresh_ratio,
        static_cast<int>(config_.mm_try_lock_update),
        static_cast<int>(config_.mm_update_on_read),
        static_cast<int>(config_.mm_update_on_write));
  }
}

void UcacheBenchServer::simulatePerRequestOverhead(const std::string& key) {
  if (config_.cpu_overhead_level == 0) {
    return;
  }

  // Level 1+: Simulate ACL/identity hash checks and key construction
  // Production ucache computes identity hashes for access control, constructs
  // CacheTable keys with region/pool prefixes, and reads timestamps.
  uint64_t hash = folly::hash::fnv64(key);
  hash = folly::hash::twang_mix64(hash);
  hash = folly::hash::fnv64_buf(key.data(), key.size(), hash);

  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  clock_gettime(CLOCK_REALTIME, &ts);

  // Level 1+: Simulate per-request memory allocations
  // Production ucache does string allocations for key construction,
  // serialization buffers, identity objects, and ACL results. These
  // allocations create jemalloc mutex contention under high concurrency,
  // which is a major contributor to production kernel CPU (~7.5% from
  // queued_spin_lock_slowpath in futex for jemalloc).
  {
    // Simulate key construction + identity string allocation
    auto buf = std::make_unique<char[]>(256);
    std::memcpy(buf.get(), key.data(), std::min(key.size(), size_t(256)));
    folly::doNotOptimizeAway(buf.get());
  }

  if (config_.cpu_overhead_level >= 2) {
    // Level 2+: More hash computation + larger allocations
    hash = folly::hash::fnv64_buf(key.data(), key.size(), hash);
    hash = folly::hash::twang_mix64(hash);
    clock_gettime(CLOCK_MONOTONIC, &ts);
    clock_gettime(CLOCK_REALTIME, &ts);

    // Simulate serialization buffer allocation (attribute serialization,
    // privacy logging buffer, Luna sampling context)
    {
      auto buf = std::make_unique<char[]>(512);
      std::memset(buf.get(), 0, 512);
      std::memcpy(buf.get(), key.data(), std::min(key.size(), size_t(512)));
      folly::doNotOptimizeAway(buf.get());
    }
  }

  if (config_.cpu_overhead_level >= 3) {
    // Level 3: Heavy allocation pressure matching production
    // Production creates multiple temporary objects per request:
    // identity context, ACL result, privacy log entry, sampling decision,
    // data access zone policy result, response attributes.
    for (int i = 0; i < 3; ++i) {
      hash = folly::hash::fnv64_buf(key.data(), key.size(), hash);
      hash = folly::hash::twang_mix64(hash);
      clock_gettime(CLOCK_MONOTONIC, &ts);

      auto buf = std::make_unique<char[]>(1024);
      std::memset(buf.get(), static_cast<int>(hash & 0xFF), 1024);
      folly::doNotOptimizeAway(buf.get());
    }
  }

  folly::doNotOptimizeAway(hash);
  folly::doNotOptimizeAway(ts);
}

// Initialize mock identity attributes matching production's authenticated
// identity context. Production builds these from TLS certificate fields,
// service identity, and connection metadata.
void UcacheBenchServer::initMockIdentityAttributes() {
  mockIdentityAttributes_ = {
      {"authn.namespace", "service_identity"},
      {"authn.name", "ucache.regional.prn:prn:facebook:ucache:us-east"},
      {"authn.cert.subject",
       "CN=ucache.regional.us-east.facebook.com,O=Facebook Inc,L=Menlo Park,ST=California,C=US"},
      {"authn.peer.ipaddress", "2401:db00:026c:6419:face:0000:03e3:0000"},
      {"authn.connection.security_protocol", "TLS_AES_256_GCM_SHA384"},
  };
}

// Serialize identity attributes matching production's
// security::authn::attributes::serializer::serialize().
// Production URI-escapes each attribute key+value and joins with '&'.
// This showed up as ~1% CPU per thread in perf profiles.
// Connection-identity authorization, invoked from
// UcacheBenchAuthInterceptor::onRequest. This is the identity-attribute
// serialization that used to run inline in runProductionGetOverhead and
// runProductionSetOverhead; production performs it inside SAP's interceptors,
// so it is driven from the interceptor lifecycle here and removed from both
// handler paths. The key-prefix ACL lookup is not part of this and stays in
// the handler.
UcacheBenchServer::AuthCheckResult UcacheBenchServer::runRequestAuthorization(
    std::string_view methodName) {
  // Identity attributes are connection-scoped, so the method name is the
  // request context available at interceptor time. The key-prefix ACL lookup
  // stays in the handler, where the cache key actually exists.
  uint64_t identityHash =
      folly::hash::fnv64_buf(methodName.data(), methodName.size());
  auto aclIt = aclPrefixTable_.find(identityHash & 0xFF);
  prodStats_.identityChecks.fetch_add(1, std::memory_order_relaxed);
  uint32_t category = 0;
  if (aclIt != aclPrefixTable_.end()) {
    prodStats_.identityAllowed.fetch_add(1, std::memory_order_relaxed);
    category = aclIt->second;
  }

  auto serializedAttrs = serializeIdentityAttributes(methodName);
  folly::doNotOptimizeAway(serializedAttrs.data());

  return AuthCheckResult{identityHash, category};
}

// Response-side audit, matching production auditing and metrics handlers that
// run on the interceptor exit path after the handler completes.
void UcacheBenchServer::runResponseAudit(uint64_t identityHash) {
  prodStats_.auditEvents.fetch_add(1, std::memory_order_relaxed);
  folly::doNotOptimizeAway(identityHash);
}

std::string UcacheBenchServer::serializeIdentityAttributes(
    std::string_view requestKey) {
  std::string serialized;
  serialized.reserve(512);

  for (size_t i = 0; i < mockIdentityAttributes_.size(); ++i) {
    if (i > 0) {
      serialized.push_back('&');
    }
    // URI-escape key and value (matches production's folly::uriEscape calls)
    std::string escapedKey;
    folly::uriEscape(mockIdentityAttributes_[i].key, escapedKey);
    std::string escapedValue;
    folly::uriEscape(mockIdentityAttributes_[i].value, escapedValue);

    serialized.append(escapedKey);
    serialized.push_back('=');
    serialized.append(escapedValue);
  }

  // Production also appends request-specific context
  std::string escapedReqKey;
  folly::uriEscape(requestKey, escapedReqKey);
  serialized.append("&req.key=");
  serialized.append(escapedReqKey);

  folly::doNotOptimizeAway(serialized.data());
  return serialized;
}

// Hot key detection matching production TLHotKeyTracker::check().
// Production calls bumpHash() on two thread-local HotHashDetectors per request
// (one for QPS hotness, one for egress hotness) and again on the egress
// detector per response. This drives L1 counter increments, conditional L2
// probes, and periodic maintenance (counter decay, threshold adjustment).
void UcacheBenchServer::runHotKeyDetection(uint64_t keyHash) {
  auto& detectors = *hotKeyDetectors_;
  // QPS detector bump (matches TLHotKeyTracker::checkHotKeyOnly)
  auto qpsResult = detectors.qpsDetector.bumpHash(keyHash);
  folly::doNotOptimizeAway(qpsResult);
  // Egress detector bump (matches TLHotKeyTracker::check egress path)
  auto egressResult = detectors.egressDetector.bumpHash(keyHash);
  folly::doNotOptimizeAway(egressResult);
}

// Egress rate limiting simulation matching production NetworkOverloadProtector.
// Production tracks per-key egress via ConcurrentLRUHashMap with
// SlidingWindowCounter + DynamicTokenBucket per entry. On every response:
// 1. Hash map lookup by key hash (ConcurrentLRUHashMap::find)
// 2. Sliding window counter read (getValue across time buckets)
// 3. Token bucket consume check (DynamicTokenBucket::consume)
// 4. Sliding window counter write (add response size)
// We simulate with a thread-local F14 map doing equivalent work.
void UcacheBenchServer::runEgressRateLimiting(
    uint64_t keyHash,
    size_t responseSize) {
  egressTrackers_->record(keyHash, responseSize);
}

// Vocabulary used to synthesize the ZSTD dictionary. Production trains its
// dictionary on real traffic; the benchmark's values are generated from a
// comparable token vocabulary on the client, so a dictionary built from these
// tokens gives a similar hit rate against the corpus without shipping a
// trained artifact.
constexpr const char* kValueTokens[] = {
    "user_id",      "session",  "timestamp",  "region",     "payload",
    "metadata",     "version",  "checksum",   "attributes", "profile",
    "account",      "status",   "created_at", "updated_at", "expires",
    "content_type", "encoding", "compressed", "shard",      "replica",
    "true",         "false",    "null",       "value",
};
constexpr size_t kNumValueTokens =
    sizeof(kValueTokens) / sizeof(kValueTokens[0]);

// Dictionary ZSTD reply compression.
//
// Production installs an mcrouter CompressionCodecMap per EventBase and
// compresses replies with a trained ZSTD dictionary, holding a per-EventBase
// ZSTD_CCtx and a shared ZSTD_CDict. That is real code and real streaming
// memory traffic that this benchmark otherwise has no analogue for. Mirrors
// mcrouter/lib/ZstdCompressionCodec: shared CDict built once, per-thread CCtx
// and output buffer reused across requests so the per-request cost is codec
// work rather than allocation.
void UcacheBenchServer::compressReplyValue(
    uint64_t keyHash,
    const void* valueData,
    size_t valueLen) {
  if (config_.zstd_compress_pct == 0 || !zstdDict_) {
    return;
  }
  // Sample by key hash so the same key is consistently compressed or not,
  // rather than flipping per request.
  if ((keyHash % 100) >= config_.zstd_compress_pct) {
    return;
  }

  auto& ctx = *zstdContexts_;
  if (!ctx.cctx) {
    ctx.cctx.reset(ZSTD_createCCtx());
    if (!ctx.cctx) {
      return;
    }
  }
  const size_t bound = ZSTD_compressBound(valueLen);
  if (ctx.out.size() < bound) {
    ctx.out.resize(bound);
  }

  const size_t written = ZSTD_compress_usingCDict(
      ctx.cctx.get(),
      ctx.out.data(),
      ctx.out.size(),
      valueData,
      valueLen,
      zstdDict_.get());
  if (ZSTD_isError(written)) {
    prodStats_.zstdErrors.fetch_add(1, std::memory_order_relaxed);
    return;
  }
  prodStats_.zstdOps.fetch_add(1, std::memory_order_relaxed);
  prodStats_.zstdBytesIn.fetch_add(valueLen, std::memory_order_relaxed);
  prodStats_.zstdBytesOut.fetch_add(written, std::memory_order_relaxed);
  folly::doNotOptimizeAway(ctx.out.data());
}

// Build the shared compression dictionary once at startup. Production trains
// its dictionary on real traffic; we synthesize one from the same token
// vocabulary the client draws values from, which gives a comparable hit rate
// against the value corpus without shipping a trained artifact.
void UcacheBenchServer::initZstdDictionary() {
  if (config_.zstd_compress_pct == 0) {
    return;
  }
  std::string sample;
  sample.reserve(config_.zstd_dict_size);
  uint64_t h = 0x9E3779B97F4A7C15ULL;
  while (sample.size() < config_.zstd_dict_size) {
    h = folly::hash::twang_mix64(h);
    sample += kValueTokens[h % kNumValueTokens];
    sample.push_back(' ');
  }
  sample.resize(config_.zstd_dict_size);

  zstdDict_.reset(
      ZSTD_createCDict(sample.data(), sample.size(), config_.zstd_level));
  if (!zstdDict_ && config_.verbose) {
    printf("WARNING: ZSTD_createCDict failed; reply compression disabled\n");
  } else if (config_.verbose) {
    printf(
        "ZSTD reply compression: %u%% of hits, level=%d, dict=%zuB\n",
        config_.zstd_compress_pct,
        config_.zstd_level,
        config_.zstd_dict_size);
  }
}

// KCB (Key Client Binding) double-lookup simulation.
// Production does TWO CacheLib lookups when KCB IDs mismatch:
// first findSlow() for master item, then another findSlow() for derived item.
// This happens for a significant fraction of requests (~20-30%).
// We simulate by doing an additional CacheLib find with a modified key.
void UcacheBenchServer::runKcbDoubleLookup(const std::string& key) {
  // Build derived key (production appends KCB version suffix)
  std::string derivedKey = key + ":kcb:v2";

  // Second CacheLib lookup (matches production findSlow for derived item)
  auto derivedHandle = cache_->find(derivedKey);
  if (derivedHandle) {
    // Production walks the derived item's payload after the second lookup.
    // Reading it here is what makes this a real memory access rather than a
    // hashtable probe that stops at a guaranteed miss.
    auto crc = computeValueChecksum(
        derivedHandle->getMemory(), derivedHandle->getSize());
    folly::doNotOptimizeAway(crc);
  }
}

// Per-thread CPU load measurement matching production shouldLoadShed().
// Production reads thread-local timing counters to estimate per-thread CPU
// load, comparing against a threshold to decide if load shedding is needed.
void UcacheBenchServer::runCpuLoadMeasurement() {
  auto& counters = *cpuLoadCounters_;

  struct timespec ts;
  clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts);
  uint64_t cpuNs = ts.tv_sec * 1000000000ULL + ts.tv_nsec;

  counters.requestsProcessed.fetch_add(1, std::memory_order_relaxed);
  counters.totalProcessingNs.store(cpuNs, std::memory_order_relaxed);

  // Simulate the load comparison (read previous + compute ratio)
  auto reqs = counters.requestsProcessed.load(std::memory_order_relaxed);
  auto totalNs = counters.totalProcessingNs.load(std::memory_order_relaxed);
  bool shouldShed = (reqs > 0 && totalNs / reqs > 50000); // 50us threshold
  folly::doNotOptimizeAway(shouldShed);
}

// Static member for FiberToken contention
std::atomic<uint64_t> UcacheBenchServer::activeFibersTotal_{0};

// Per-request heap allocations matching production ucache patterns.
// Production does 5-8 heap allocations per request through key construction,
// fiber task capture, egress tracking, and IOBuf operations.
// Each allocation goes through jemalloc, which under contention from 300+
// threads does mmap/munmap syscalls that show up as %sys.
void UcacheBenchServer::runPerRequestAllocations(
    const std::string& key,
    size_t valueLen) {
  // 1. UcacheStoredKey: std::string cachelibKey_ (key_len + 1 byte for appId)
  // Production: UcacheKey.h:34-51
  std::string storedKey(key.size() + 1, '\0');
  storedKey[0] = static_cast<char>(0x01); // appId byte
  std::memcpy(storedKey.data() + 1, key.data(), key.size());
  folly::doNotOptimizeAway(storedKey.data());

  // 2. McStoredKey hashAlias: std::string (matches ct_item.h:135)
  // Production resolves hash aliases for routing
  std::string hashAlias = key.substr(0, std::min(key.size(), size_t(16)));
  folly::doNotOptimizeAway(hashAlias.data());

  // 3. McStoredKey ticket: std::string (matches ct_item.h:137)
  // Production extracts ticket from request context
  std::string ticket(32, 'T');
  folly::doNotOptimizeAway(ticket.data());

  // 4. Fiber task lambda capture allocation.
  // Only stand in for it when fibers are disabled; with fibers on,
  // ucacheBenchOnRequestCommon already does a real addTaskEager heap capture,
  // so simulating one here double-counts the allocation.
  if (!config_.fibers_enabled) {
    auto lambdaCapture = std::make_unique<char[]>(256);
    std::memset(lambdaCapture.get(), 0, 256);
    folly::doNotOptimizeAway(lambdaCapture.get());
  }

  // 5. KCB derived key construction (matches KcbKeyUtil.cpp:13-19)
  // Production: fmt::format("{}:kcb:{}", appKey, kcbId)
  std::string derivedKey = storedKey + ":kcb:12345";
  folly::doNotOptimizeAway(derivedKey.data());

  // 6. Egress hash computation with vector allocation
  // Production: UcacheThriftCallback.h:141 allocates vector for multi-get
  // We simulate a small vector allocation per request
  std::vector<std::optional<uint64_t>> egressHashes(4);
  for (size_t i = 0; i < egressHashes.size(); ++i) {
    egressHashes[i] = folly::hash::twang_mix64(folly::hash::fnv64(key) + i);
  }
  folly::doNotOptimizeAway(egressHashes.data());

  // 7. convertToIOBuf std::function allocation
  // Production: CacheAllocator.h:4567 allocates a type-erased std::function
  // for the IOBuf converter lambda per cache hit
  if (valueLen > 0) {
    std::function<void(void*)> freeFunc = [](void* ptr) {
      folly::doNotOptimizeAway(ptr);
    };
    folly::doNotOptimizeAway(&freeFunc);
  }
}

// FiberToken global atomic contention matching production.
// Production increments a global atomic on fiber entry and decrements on exit.
// With 300+ IO threads, this creates massive cache-line bouncing as the
// atomic counter ping-pongs between L1 caches on different cores.
// This shows up as %sys because cache-line invalidation protocols involve
// inter-core messaging handled by the kernel's cache coherence mechanisms.
void UcacheBenchServer::runFiberTokenContention() {
  // Increment on "fiber entry" (matches FiberToken constructor)
  auto before = activeFibersTotal_.fetch_add(1, std::memory_order_relaxed);
  folly::doNotOptimizeAway(before);

  // Per-thread counter increment (matches ++ctx.numActiveFibers_)
  auto& counters = *cpuLoadCounters_;
  counters.requestsProcessed.fetch_add(1, std::memory_order_relaxed);

  // Decrement on "fiber exit" (matches FiberToken destructor)
  activeFibersTotal_.fetch_sub(1, std::memory_order_relaxed);
}

// Configurable CPU busy-work per request.
// Burns cpu_work_us microseconds of CPU doing real computation (hash chains)
// to simulate aggregate production overhead that can't be individually
// replicated.
void UcacheBenchServer::runCpuBusyWork(const std::string& key) {
  if (config_.cpu_work_us == 0) {
    return;
  }
  struct timespec start, now;
  clock_gettime(CLOCK_MONOTONIC, &start);
  uint64_t hash = folly::hash::fnv64(key);
  uint64_t targetNs = static_cast<uint64_t>(config_.cpu_work_us) * 1000;
  for (;;) {
    // Do real computation to burn CPU
    for (int i = 0; i < 64; ++i) {
      hash = folly::hash::twang_mix64(hash);
    }
    folly::doNotOptimizeAway(hash);
    clock_gettime(CLOCK_MONOTONIC, &now);
    uint64_t elapsedNs = (now.tv_sec - start.tv_sec) * 1000000000ULL +
        (now.tv_nsec - start.tv_nsec);
    if (elapsedNs >= targetNs) {
      break;
    }
  }
}

// Simulate downstream I/O by yielding the fiber for io_latency_us microseconds.
// Each yield causes a fiber context switch, matching production's pattern where
// request handlers make downstream service calls that suspend the fiber.
void UcacheBenchServer::simulateIOLatency() {
  if (config_.io_latency_us == 0) {
    return;
  }
  if (folly::fibers::onFiber()) {
    // Use Baton::try_wait_for which suspends the fiber and schedules a timer.
    // This generates real kernel context switches (futex) matching production's
    // pattern where fibers wait on downstream I/O.
    folly::fibers::Baton baton;
    baton.try_wait_for(std::chrono::microseconds(config_.io_latency_us));
  }
}

// Build compound key matching production McStoredKey construction.
// Production builds: UcacheStoredKey(key, hashAlias, kcbId, ticket)
// This involves string concatenation, hashing, and memory allocation.
std::string UcacheBenchServer::buildCompoundKey(const std::string& key) {
  // Matches createMcStoredKeyFromRequest: prefix + key + kcbId suffix
  // Production allocates UcacheStoredKey with region prefix, pool name, etc.
  std::string compound;
  compound.reserve(key.size() + 32);
  compound.append("uc:"); // region prefix (production: "uc:")
  compound.append(config_.pool_name); // pool name
  compound.push_back(':');
  compound.append(key); // actual key
  compound.append(":v1"); // version suffix
  return compound;
}

// Production-like GET overhead: key construction, hashing, ACL, stats,
// timestamps, checksum, serialization, IOBuf processing
void UcacheBenchServer::runProductionGetOverhead(
    const std::string& key,
    bool hit,
    const void* valueData,
    size_t valueLen) {
  // 1. Key construction (matches createMcStoredKey)
  auto compoundKey = buildCompoundKey(key);

  // 2. Key hashing (matches getHashForKey using MurmurHash2)
  uint64_t keyHash =
      facebook::cachelib::MurmurHash2()(compoundKey.data(), compoundKey.size());
  folly::doNotOptimizeAway(keyHash);

  // 3. Timestamp reads (matches ucache::gettime() called at request start)
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);

  // 4. ACL prefix check (matches prefixAclsHandler_->checkAcl). This stays in
  // the handler because it is keyed on the cache key, which does not exist yet
  // at interceptor time. Step 5, identity-attribute serialization, moved to
  // UcacheBenchAuthInterceptor: it is connection-scoped, and production runs it
  // inside SAP's interceptors.
  uint64_t prefixHash =
      folly::hash::fnv64_buf(key.data(), std::min(key.size(), size_t(8)));
  auto aclIt = aclPrefixTable_.find(prefixHash & 0xFF);
  prodStats_.aclChecks.fetch_add(1, std::memory_order_relaxed);
  if (aclIt != aclPrefixTable_.end()) {
    prodStats_.aclAllowed.fetch_add(1, std::memory_order_relaxed);
  }
  folly::doNotOptimizeAway(aclIt);

  // 6. Overload protection check (matches OverloadProtector::onRequest)
  // Production reads atomic counters to check CPU and network overload
  auto inflight =
      prodStats_.inflightRequests.fetch_add(1, std::memory_order_relaxed);
  folly::doNotOptimizeAway(inflight);

  // 7. Stats tracking (matches many USTAT_INCR / STAT_INCREMENT calls)
  // Production increments: requests, keyBytesTotal, prefixCounters,
  // get_hit/get_miss, tickets_checked, inflight_requests
  prodStats_.totalRequests.fetch_add(1, std::memory_order_relaxed);
  prodStats_.keyBytesTotal.fetch_add(key.size(), std::memory_order_relaxed);
  if (hit) {
    prodStats_.getHits.fetch_add(1, std::memory_order_relaxed);
    prodStats_.prefixCounterHits.fetch_add(1, std::memory_order_relaxed);
  } else {
    prodStats_.getMisses.fetch_add(1, std::memory_order_relaxed);
  }

  // 8. Ticket staleness check (matches checkTicketStaleness)
  // Production: reads FOLLY_SETTING, compares HLC tickets
  prodStats_.ticketChecks.fetch_add(1, std::memory_order_relaxed);

  // 9. Overload check completion + egress hash
  // Production: computeAndStoreEgressHash, enforceEgressLimit
  uint64_t egressHash = folly::hash::twang_mix64(keyHash);
  folly::doNotOptimizeAway(egressHash);
  prodStats_.overloadChecks.fetch_add(1, std::memory_order_relaxed);

  // 9b. Hot key detection (matches TLHotKeyTracker::check per request)
  // Production bumps two thread-local HotHashDetectors per request
  runHotKeyDetection(keyHash);

  // 9c. Egress rate limiting (matches NetworkOverloadProtector::checkStatus)
  // Production tracks per-key egress via ConcurrentLRUHashMap + sliding window
  if (hit && valueLen > 0) {
    runEgressRateLimiting(keyHash, valueLen);
  }

  // 9d. KCB double-lookup (matches production Key Client Binding)
  // Production does a second CacheLib find for ~20-30% of requests
  if ((keyHash & 0x3) == 0) { // ~25% of requests
    runKcbDoubleLookup(key);
  }

  // 9e. Per-thread CPU load measurement (matches shouldLoadShed)
  runCpuLoadMeasurement();

  // 10. CRC32C checksum on value data (matches production integrity checks)
  // Production computes CRC32C on item data for integrity verification.
  // Uses hardware-accelerated CRC32C (SSE4.2 on x86).
  if (hit && valueData && valueLen > 0) {
    auto crc = computeValueChecksum(valueData, valueLen);
    folly::doNotOptimizeAway(crc);
  }

  // 10b. Dictionary ZSTD reply compression (matches the mcrouter
  // CompressionCodecMap production installs per EventBase).
  if (hit && valueData && valueLen > 0) {
    compressReplyValue(keyHash, valueData, valueLen);
  }

  // 11. Response timestamp (matches ServiceRouterLoggingHandler post-write)
  clock_gettime(CLOCK_MONOTONIC, &ts);
  folly::doNotOptimizeAway(ts);

  // 12. Per-request heap allocations (matches production key construction,
  // fiber task capture, egress hash vector, convertToIOBuf std::function)
  runPerRequestAllocations(key, hit ? valueLen : 0);

  // 13. FiberToken global atomic contention
  // (matches UcacheIOThreadContext::FiberToken inc/dec per request)
  runFiberTokenContention();

  // Decrement inflight
  prodStats_.inflightRequests.fetch_sub(1, std::memory_order_relaxed);
}

// Production-like SET overhead
void UcacheBenchServer::runProductionSetOverhead(
    const std::string& key,
    const void* valueData,
    size_t valueLen) {
  auto compoundKey = buildCompoundKey(key);
  uint64_t keyHash =
      facebook::cachelib::MurmurHash2()(compoundKey.data(), compoundKey.size());
  folly::doNotOptimizeAway(keyHash);

  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);

  // ACL check
  uint64_t prefixHash =
      folly::hash::fnv64_buf(key.data(), std::min(key.size(), size_t(8)));
  auto aclIt = aclPrefixTable_.find(prefixHash & 0xFF);
  prodStats_.aclChecks.fetch_add(1, std::memory_order_relaxed);
  if (aclIt != aclPrefixTable_.end()) {
    prodStats_.aclAllowed.fetch_add(1, std::memory_order_relaxed);
  }

  // Auth attribute serialization now runs once per request in
  // UcacheBenchAuthInterceptor, on both the GET and SET paths, so it is not
  // repeated here.

  // CRC32C checksum on incoming value (production verifies value integrity)
  if (valueData && valueLen > 0) {
    auto crc = computeValueChecksum(valueData, valueLen);
    folly::doNotOptimizeAway(crc);
  }

  // Hot key detection (same as GET path)
  runHotKeyDetection(keyHash);

  // Egress rate limiting (SET responses also tracked in production)
  if (valueLen > 0) {
    runEgressRateLimiting(keyHash, valueLen);
  }

  // KCB double-lookup (~25% of requests)
  if ((keyHash & 0x3) == 0) {
    runKcbDoubleLookup(key);
  }

  // Per-thread CPU load measurement
  runCpuLoadMeasurement();

  // Stats
  auto inflight =
      prodStats_.inflightRequests.fetch_add(1, std::memory_order_relaxed);
  folly::doNotOptimizeAway(inflight);
  prodStats_.totalRequests.fetch_add(1, std::memory_order_relaxed);
  prodStats_.keyBytesTotal.fetch_add(key.size(), std::memory_order_relaxed);
  prodStats_.setStored.fetch_add(1, std::memory_order_relaxed);
  prodStats_.overloadChecks.fetch_add(1, std::memory_order_relaxed);

  clock_gettime(CLOCK_MONOTONIC, &ts);
  folly::doNotOptimizeAway(ts);

  // Per-request heap allocations (same as GET path)
  runPerRequestAllocations(key, valueLen);

  // FiberToken global atomic contention
  runFiberTokenContention();

  prodStats_.inflightRequests.fetch_sub(1, std::memory_order_relaxed);
}

// Simulate CRC32C checksum computation on response values.
// Production ucache computes checksums for data integrity verification
// (matching CacheLib's item checksum and mcrouter's payload CRC).
// CRC32C uses hardware acceleration (SSE4.2) on x86, making it fast but
// still measurably present in perf profiles at high QPS.
uint32_t UcacheBenchServer::computeValueChecksum(const void* data, size_t len) {
  return folly::crc32c(
      reinterpret_cast<const uint8_t*>(data), len, /*startingChecksum=*/0);
}

UcbGetReply UcacheBenchServer::processUcbGetSync(const UcbGetRequest& req) {
  UcbGetReply reply;
  reply.result() = carbon::Result::NOTFOUND;

  try {
    std::string keyStr = req.key()->fullKey().str();

    if (!config_.production_features_enabled) {
      simulatePerRequestOverhead(keyStr);
    }

    std::optional<BucketLocks::ReadLockHolder> bucketLock;
    if (bucketLocks_) {
      bucketLock.emplace(
          bucketLocks_->lockShared(keyStr.data(), keyStr.size()));
    }

    auto item = cache_->find(keyStr);
    bool hit = item != nullptr;

    // Production-like per-request overhead (after cache lookup, like
    // production)
    if (config_.production_features_enabled) {
      const void* valPtr = hit ? item->getMemory() : nullptr;
      size_t valLen = hit ? item->getSize() : 0;
      runProductionGetOverhead(keyStr, hit, valPtr, valLen);
    }

    runCpuBusyWork(keyStr);
    simulateIOLatency();

    if (hit) {
      reply.result() = carbon::Result::FOUND;
      auto valueView = item->getMemory();
      reply.value() = *folly::IOBuf::copyBuffer(
          reinterpret_cast<const char*>(valueView), item->getSize());
      reply.flags() =
          apache::thrift::is_non_optional_field_set_manually_or_by_serializer(
              req.flags())
          ? req.flags().value()
          : 0;
      recordGet(true);
    } else {
      reply.result() = carbon::Result::NOTFOUND;
      recordGet(false);
    }
  } catch (const std::exception& ex) {
    printf("Error processing get request: %s\n", ex.what());
    reply.result() = carbon::Result::REMOTE_ERROR;
    reply.message() = ex.what();
  }

  return reply;
}

folly::SemiFuture<UcbGetReply> UcacheBenchServer::processUcbGet(
    const UcbGetRequest& req) {
  return folly::makeSemiFuture(processUcbGetSync(req));
}

UcbSetReply UcacheBenchServer::processUcbSetSync(const UcbSetRequest& req) {
  UcbSetReply reply;
  reply.result() = carbon::Result::NOTSTORED;

  try {
    std::string keyStr = req.key()->fullKey().str();

    if (!config_.production_features_enabled) {
      simulatePerRequestOverhead(keyStr);
    }

    const auto& valueIoBuf = req.value();
    auto valueStr = valueIoBuf->to<std::string>();

    if (config_.production_features_enabled) {
      runProductionSetOverhead(keyStr, valueStr.data(), valueStr.size());
    }

    runCpuBusyWork(keyStr);
    simulateIOLatency();

    std::optional<BucketLocks::WriteLockHolder> bucketLock;
    if (bucketLocks_) {
      bucketLock.emplace(
          bucketLocks_->lockExclusive(keyStr.data(), keyStr.size()));
    }

    auto item = cache_->allocate(poolId_, keyStr, valueStr.size());
    if (item) {
      std::memcpy(item->getMemory(), valueStr.data(), valueStr.size());
      cache_->insertOrReplace(item);
      reply.result() = carbon::Result::STORED;
      reply.flags() =
          apache::thrift::is_non_optional_field_set_manually_or_by_serializer(
              req.flags())
          ? req.flags().value()
          : 0;
      recordSet();
    } else {
      reply.result() = carbon::Result::NOTSTORED;
      reply.message() = "allocate failed";
    }
  } catch (const std::exception& ex) {
    printf("Error processing set request: %s\n", ex.what());
    reply.result() = carbon::Result::REMOTE_ERROR;
    reply.message() = ex.what();
  }

  return reply;
}

folly::SemiFuture<UcbSetReply> UcacheBenchServer::processUcbSet(
    const UcbSetRequest& req) {
  return folly::makeSemiFuture(processUcbSetSync(req));
}

UcbDeleteReply UcacheBenchServer::processUcbDeleteSync(
    const UcbDeleteRequest& req) {
  UcbDeleteReply reply;
  reply.result() = carbon::Result::NOTFOUND;

  try {
    std::string keyStr = req.key()->fullKey().str();

    auto removeResult = cache_->remove(keyStr);
    if (removeResult == CacheAllocator::RemoveRes::kSuccess) {
      reply.result() = carbon::Result::DELETED;
      reply.flags() =
          apache::thrift::is_non_optional_field_set_manually_or_by_serializer(
              req.flags())
          ? req.flags().value()
          : 0;
      recordDelete();
    } else {
      reply.result() = carbon::Result::NOTFOUND;
    }
  } catch (const std::exception& ex) {
    printf("Error processing delete request: %s\n", ex.what());
    reply.result() = carbon::Result::REMOTE_ERROR;
    reply.message() = ex.what();
  }

  return reply;
}

folly::SemiFuture<UcbDeleteReply> UcacheBenchServer::processUcbDelete(
    const UcbDeleteRequest& req) {
  return folly::makeSemiFuture(processUcbDeleteSync(req));
}

void UcacheBenchServer::printStats() {
  if (cache_) {
    // Simplified stats printing - the exact field names vary by CacheLib
    // version
    printf(
        "Cache stats available - use cache_->getGlobalCacheStats() for detailed metrics\n");
  }
}

void UcacheBenchServer::prepareBenchmarkMetrics() {
  currentPhase_.store(TrackingPhase::NONE);
  benchmarkMetrics_.reset();
  benchmarkMetricsPrepared_.store(true);
}

void UcacheBenchServer::setTrackingPhase(TrackingPhase phase) {
  const auto oldPhase = currentPhase_.load();

  // Reset before publishing the phase so live request increments cannot be
  // erased after measurement starts.
  if (phase == TrackingPhase::WARMUP && oldPhase != TrackingPhase::WARMUP) {
    warmupMetrics_.reset();
    currentPhase_.store(phase);
    printf("[Server] Starting warmup phase metrics tracking\n");
  } else if (
      phase == TrackingPhase::BENCHMARK &&
      oldPhase != TrackingPhase::BENCHMARK) {
    if (!benchmarkMetricsPrepared_.exchange(false)) {
      benchmarkMetrics_.reset();
    }
    currentPhase_.store(phase);
    printf("[Server] Starting benchmark phase metrics tracking\n");
  } else {
    currentPhase_.store(phase);
  }
}

void UcacheBenchServer::recordGet(bool hit) {
  const auto phase = currentPhase_.load();
  if (phase == TrackingPhase::WARMUP) {
    warmupMetrics_.getRequests.fetch_add(1, std::memory_order_relaxed);
    if (hit) {
      warmupMetrics_.getHits.fetch_add(1, std::memory_order_relaxed);
    } else {
      warmupMetrics_.getMisses.fetch_add(1, std::memory_order_relaxed);
    }
  } else if (phase == TrackingPhase::BENCHMARK) {
    benchmarkMetrics_.getRequests.fetch_add(1, std::memory_order_relaxed);
    if (hit) {
      benchmarkMetrics_.getHits.fetch_add(1, std::memory_order_relaxed);
    } else {
      benchmarkMetrics_.getMisses.fetch_add(1, std::memory_order_relaxed);
    }
  }
}

void UcacheBenchServer::recordSet() {
  const auto phase = currentPhase_.load();
  if (phase == TrackingPhase::WARMUP) {
    warmupMetrics_.setRequests.fetch_add(1, std::memory_order_relaxed);
  } else if (phase == TrackingPhase::BENCHMARK) {
    benchmarkMetrics_.setRequests.fetch_add(1, std::memory_order_relaxed);
  }
}

void UcacheBenchServer::recordDelete() {
  const auto phase = currentPhase_.load();
  if (phase == TrackingPhase::WARMUP) {
    warmupMetrics_.deleteRequests.fetch_add(1, std::memory_order_relaxed);
  } else if (phase == TrackingPhase::BENCHMARK) {
    benchmarkMetrics_.deleteRequests.fetch_add(1, std::memory_order_relaxed);
  }
}

void UcacheBenchServer::printFinalResults(double benchmarkDurationSec) const {
  const auto& metrics = benchmarkMetrics_;

  uint64_t getReqs = metrics.getRequests.load();
  uint64_t getHits = metrics.getHits.load();
  uint64_t getMisses = metrics.getMisses.load();
  uint64_t setReqs = metrics.setRequests.load();
  uint64_t deleteReqs = metrics.deleteRequests.load();
  uint64_t totalOps = getReqs + setReqs + deleteReqs;

  double qps =
      (benchmarkDurationSec > 0) ? totalOps / benchmarkDurationSec : 0.0;
  double hitRatio = (getReqs > 0) ? (100.0 * getHits / getReqs) : 0.0;

  // Print in format parseable by benchpress
  printf("\n");
  printf("========================================\n");
  printf("     UCACHEBENCH SERVER RESULTS\n");
  printf("========================================\n");
  printf("Benchmark Duration: %.3f seconds\n", benchmarkDurationSec);
  printf("\n");
  printf("Operations:\n");
  printf("  GET requests:    %lu\n", getReqs);
  printf("  GET hits:        %lu\n", getHits);
  printf("  GET misses:      %lu\n", getMisses);
  printf("  SET requests:    %lu\n", setReqs);
  printf("  DELETE requests: %lu\n", deleteReqs);
  printf("  Total ops:       %lu\n", totalOps);
  printf("\n");
  printf("Performance:\n");
  printf("  QPS:        %.1f\n", qps);
  printf("  Hit Ratio:  %.2f%%\n", hitRatio);
  {
    // Reply-compression accounting. Without this there is no way to tell a
    // codec that is running cheaply from one that is not running at all.
    uint64_t zIn = prodStats_.zstdBytesIn.load();
    uint64_t zOut = prodStats_.zstdBytesOut.load();
    uint64_t zErr = prodStats_.zstdErrors.load();
    uint64_t zstdOps = prodStats_.zstdOps.load();
    uint64_t zOps = zstdOps > 0 ? zstdOps : 1;
    printf(
        "  ZSTD:       pct=%u ops=%lu in_bytes=%lu out_bytes=%lu errors=%lu "
        "ratio=%.2fx in_per_op=%.1fB out_per_op=%.1fB\n",
        config_.zstd_compress_pct,
        zstdOps,
        zIn,
        zOut,
        zErr,
        zOut > 0 ? static_cast<double>(zIn) / zOut : 0.0,
        static_cast<double>(zIn) / zOps,
        static_cast<double>(zOut) / zOps);
  }
  printf("========================================\n");
  printf("\n");

  // Also print warmup stats for reference
  const auto& warmup = warmupMetrics_;
  uint64_t warmupTotalOps = warmup.getRequests.load() +
      warmup.setRequests.load() + warmup.deleteRequests.load();
  if (warmupTotalOps > 0) {
    printf("Warmup Stats (for reference):\n");
    printf(
        "  GET requests: %lu (hits: %lu, misses: %lu)\n",
        warmup.getRequests.load(),
        warmup.getHits.load(),
        warmup.getMisses.load());
    printf("  SET requests: %lu\n", warmup.setRequests.load());
    printf("  Total ops:    %lu\n", warmupTotalOps);
    printf("\n");
  }
  fflush(stdout);
}

void UcacheBenchServer::startPeriodicStats(uint32_t intervalSec) {
  if (intervalSec == 0) {
    return;
  }
  statsRunning_.store(true);
  statsThread_ =
      std::thread([this, intervalSec]() { periodicStatsLoop(intervalSec); });
}

void UcacheBenchServer::stopPeriodicStats() {
  if (statsRunning_.load()) {
    statsRunning_.store(false);
    statsCv_.notify_all();
    if (statsThread_.joinable()) {
      statsThread_.join();
    }
  }
}

void UcacheBenchServer::periodicStatsLoop(uint32_t intervalSec) {
  // Previous snapshot for computing interval QPS
  uint64_t prevTotalOps = 0;
  auto prevTime = std::chrono::steady_clock::now();
  auto phaseStartTime = prevTime;
  TrackingPhase prevPhase = TrackingPhase::NONE;

  while (statsRunning_.load()) {
    {
      std::unique_lock<std::mutex> lock(statsMutex_);
      statsCv_.wait_for(lock, std::chrono::seconds(intervalSec), [this]() {
        return !statsRunning_.load();
      });
    }

    if (!statsRunning_.load()) {
      break;
    }

    auto phase = currentPhase_.load();
    if (phase == TrackingPhase::NONE) {
      continue;
    }

    // Reset snapshot on phase transition and skip this iteration.
    // Without the continue, intervalElapsed would be nearly zero (since
    // prevTime was just set) while totalOps could already have accumulated
    // operations, producing an astronomically high intervalQps spike.
    if (phase != prevPhase) {
      prevTotalOps = 0;
      prevTime = std::chrono::steady_clock::now();
      phaseStartTime = prevTime;
      prevPhase = phase;
      continue;
    }

    const PhaseMetrics& metrics =
        (phase == TrackingPhase::WARMUP) ? warmupMetrics_ : benchmarkMetrics_;

    uint64_t getReqs = metrics.getRequests.load(std::memory_order_relaxed);
    uint64_t getHits = metrics.getHits.load(std::memory_order_relaxed);
    uint64_t setReqs = metrics.setRequests.load(std::memory_order_relaxed);
    uint64_t deleteReqs =
        metrics.deleteRequests.load(std::memory_order_relaxed);
    uint64_t totalOps = getReqs + setReqs + deleteReqs;

    auto periodicNow = std::chrono::steady_clock::now();
    double intervalElapsed =
        std::chrono::duration<double>(periodicNow - prevTime).count();
    double phaseElapsed =
        std::chrono::duration<double>(periodicNow - phaseStartTime).count();

    double intervalQps = (intervalElapsed > 0)
        ? (totalOps - prevTotalOps) / intervalElapsed
        : 0.0;
    double avgQps = (phaseElapsed > 0) ? totalOps / phaseElapsed : 0.0;
    double hitRatio = (getReqs > 0) ? (100.0 * getHits / getReqs) : 0.0;

    const char* phaseName =
        (phase == TrackingPhase::WARMUP) ? "WARMUP" : "BENCHMARK";

    printf(
        "[Server %s] %.0fs elapsed | QPS: %.0f (avg: %.0f) | "
        "hit_ratio: %.2f%% | ops: %lu (GET: %lu, SET: %lu, DEL: %lu)\n",
        phaseName,
        phaseElapsed,
        intervalQps,
        avgQps,
        hitRatio,
        totalOps,
        getReqs,
        setReqs,
        deleteReqs);
    fflush(stdout);

    prevTotalOps = totalOps;
    prevTime = periodicNow;
  }
}

} // namespace ucachebench
} // namespace facebook
