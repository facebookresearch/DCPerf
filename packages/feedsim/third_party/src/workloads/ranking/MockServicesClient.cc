// Copyright (c) Meta Platforms, Inc. and affiliates.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

#include "MockServicesClient.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <exception>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <vector>
#include <string>
#include <thread>
#include <utility>

#include <cstdlib>
#include <cstring>
#include <unistd.h>

#include <folly/SocketAddress.h>
#include <folly/io/async/AsyncSSLSocket.h>
#include <folly/io/async/AsyncSocket.h>
#include <folly/io/async/SSLContext.h>

#include <openssl/ssl.h>

#include <thrift/lib/cpp2/async/RocketClientChannel.h>
#include <thrift/lib/thrift/gen-cpp2/RpcMetadata_types.h>

#include "mock_services/gen-cpp2/MockServiceAsyncClient.h"

namespace {
class MockConnectCallback final : public folly::AsyncSocket::ConnectCallback {
 public:
  folly::Promise<folly::Unit> promise;

  void connectSuccess() noexcept override {
    promise.setValue(folly::unit);
  }

  void connectErr(const folly::AsyncSocketException& error) noexcept override {
    promise.setException(error);
  }
};

// LeafNodeRank uses gengetopt (not gflags) for CLI parsing, so we cannot add
// CLI flags here. Read knobs from env vars instead. Set MOCK_TLS=1 to use
// AsyncSSLSocket (with ALPN "rs" so the server routes the connection into
// the Rocket transport). MOCK_ZSTD_FRAC controls per-channel ZSTD compression:
// set to a float in [0.0, 1.0] to enable ZSTD on that fraction of the
// MockServicesClient instances (each leaf builds one client per SREventBase).
// Fractional enablement models a partial downstream-service compression
// footprint instead of all-or-nothing.
// MOCK_COMPRESS_ZSTD remains supported for backwards compat: =1 maps to
// frac=1.0, =0 maps to frac=0.0. Default if both unset: frac=1.0.
bool envBoolTrue(const char* name, bool default_value) {
  const char* v = std::getenv(name);
  if (v == nullptr) {
    return default_value;
  }
  return std::strcmp(v, "1") == 0 || std::strcmp(v, "true") == 0 ||
      std::strcmp(v, "TRUE") == 0;
}
double envFloat(const char* name, double default_value) {
  const char* v = std::getenv(name);
  if (v == nullptr) {
    return default_value;
  }
  try {
    double parsed = std::stod(v);
    if (parsed < 0.0) {
      return 0.0;
    }
    if (parsed > 1.0) {
      return 1.0;
    }
    return parsed;
  } catch (const std::exception&) {
    return default_value;
  }
}
// Resolve the effective ZSTD fraction once per process. MOCK_ZSTD_FRAC wins
// when set; otherwise fall back to legacy MOCK_COMPRESS_ZSTD; otherwise 1.0.
double resolveZstdFraction() {
  const char* frac_env = std::getenv("MOCK_ZSTD_FRAC");
  if (frac_env != nullptr) {
    return envFloat("MOCK_ZSTD_FRAC", 1.0);
  }
  const char* legacy = std::getenv("MOCK_COMPRESS_ZSTD");
  if (legacy != nullptr) {
    return envBoolTrue("MOCK_COMPRESS_ZSTD", true) ? 1.0 : 0.0;
  }
  return 1.0;
}
// Process-global construction counter assigns each new MockServicesClient a
// monotonic index. The index modulo 100 vs (frac * 100) gives a deterministic
// per-instance decision: e.g. frac=0.5 -> every other client gets ZSTD.
std::atomic<std::size_t> g_mock_client_idx{0};

struct alignas(64) MockClientCounters {
  std::atomic<uint64_t> real_rpcs{0};
  std::atomic<uint64_t> keepalives{0};
  std::atomic<uint64_t> recent_activity{0};
  std::atomic<uint64_t> real_in_flight{0};
  std::atomic<uint64_t> keepalive_in_flight{0};
};

std::array<MockClientCounters, 256> g_mock_client_counters;

MockClientCounters& countersFor(folly::EventBase* evb) {
  const auto address = reinterpret_cast<uintptr_t>(evb);
  return g_mock_client_counters[
      ((address >> 6) ^ (address >> 18)) % g_mock_client_counters.size()];
}
} // namespace

namespace ranking {

// Runs getStatus probes on the client EventBase.
class MockServicesClient::KeepaliveTimer : public folly::AsyncTimeout {
 public:
  KeepaliveTimer(
      folly::EventBase* evb,
      MockServicesClient* parent,
      std::chrono::milliseconds interval)
      : folly::AsyncTimeout(evb), parent_(parent), interval_(interval) {}

  // Caller must invoke from the EventBase thread (or via
  // runInEventBaseThread). scheduleTimeout itself is thread-affine.
  void start() {
    scheduleTimeout(interval_);
  }

  void timeoutExpired() noexcept override {
    const auto policy = parent_->idle_keepalive_policy_;
    const auto decision = policy->onTimer(IdleKeepalivePolicy::Clock::now());
    scheduleTimeout(decision.delay);
    if (!decision.send) {
      auto& counters = countersFor(parent_->evb_);
      switch (decision.reason) {
        case IdleKeepalivePolicy::Reason::RecentActivity:
          counters.recent_activity.fetch_add(1, std::memory_order_relaxed);
          break;
        case IdleKeepalivePolicy::Reason::RealRequest:
          counters.real_in_flight.fetch_add(1, std::memory_order_relaxed);
          break;
        case IdleKeepalivePolicy::Reason::KeepalivePending:
          counters.keepalive_in_flight.fetch_add(1, std::memory_order_relaxed);
          break;
        case IdleKeepalivePolicy::Reason::Idle:
          break;
      }
      return;
    }

    try {
      std::string probe(4, '\0');
      writeBigEndianResponseSize(probe.data(), 4);
      countersFor(parent_->evb_).keepalives.fetch_add(
          1, std::memory_order_relaxed);
      parent_->client_->semifuture_getStatus(probe, /*latency_us=*/0)
          .deferEnsure([policy]() {
            policy->keepaliveFinished(IdleKeepalivePolicy::Clock::now());
          })
          .via(parent_->evb_)
          .thenValue([](std::string&&) {})
          .thenError(folly::tag_t<std::exception>{}, [](const std::exception&) {
            // Swallow transport errors silently. The next iter will retry.
          });
    } catch (...) {
      policy->keepaliveFinished(IdleKeepalivePolicy::Clock::now());
      // Defensive — never let the timer callback propagate.
    }
  }

 private:
  MockServicesClient* parent_;
  std::chrono::milliseconds interval_;
};

MockServicesClient::MockServicesClient(
    folly::EventBase* evb,
    const std::string& host,
    uint16_t port,
    std::chrono::milliseconds keepalive_interval,
    const MockServicesConnectionOptions& connection_options)
    : evb_(evb),
      idle_keepalive_policy_(keepalive_interval.count() > 0
          ? std::make_shared<IdleKeepalivePolicy>(
                keepalive_interval, IdleKeepalivePolicy::Clock::now())
          : nullptr) {
  if (evb_ == nullptr) {
    throw std::invalid_argument(
        "MockServicesClient: EventBase must not be null");
  }
  if (connection_options.retries < 0 ||
      connection_options.initial_backoff.count() <= 0 ||
      connection_options.max_backoff < connection_options.initial_backoff ||
      connection_options.probe_timeout.count() <= 0) {
    throw std::invalid_argument(
        "Invalid mock_services connection retry options");
  }

  // RocketClientChannel must be created on the EventBase thread. Use
  // runInEventBaseThreadAndWait so this constructor remains usable from
  // any thread (typically the main thread during ThreadStartup).
  const bool use_tls = envBoolTrue("MOCK_TLS", false);
  // Per-channel ZSTD fraction: read MOCK_ZSTD_FRAC once per process; each
  // new MockServicesClient gets a monotonic index and decides ZSTD on/off
  // deterministically. This models a partial downstream-service compression
  // footprint (some services compress, others don't).
  static const double kZstdFrac = resolveZstdFraction();
  const std::size_t my_idx =
      g_mock_client_idx.fetch_add(1, std::memory_order_relaxed);
  const int frac_bucket = static_cast<int>(kZstdFrac * 100);
  const bool use_zstd = (my_idx % 100) < static_cast<std::size_t>(frac_bucket);
  LOG_FIRST_N(INFO, 1) << "MockServicesClient: ZSTD fraction = " << kZstdFrac
                       << " (per-channel deterministic enable, " << frac_bucket
                       << " of every 100 channels)";
  // Optional local source IPs partition ephemeral-port capacity while keeping
  // one logical client per worker/EventBase. Select once so retries preserve
  // the client index, source partition and compression choice.
  std::string source_ip;
  const char* source_ips = std::getenv("MOCK_CONNECT_BIND_IPS");
  if (source_ips != nullptr && source_ips[0] != '\0') {
    std::istringstream input(source_ips);
    std::vector<std::string> addresses;
    std::string address;
    while (std::getline(input, address, ',')) {
      if (address.empty()) {
        throw std::invalid_argument("Empty IP in MOCK_CONNECT_BIND_IPS");
      }
      folly::SocketAddress parsed(address, 0, /*allowNameLookup=*/false);
      addresses.push_back(parsed.getAddressStr());
    }
    if (addresses.empty()) {
      throw std::invalid_argument("MOCK_CONNECT_BIND_IPS must contain IPs");
    }
    source_ip = addresses[my_idx % addresses.size()];
  }
  folly::SocketAddress addr(host, port, /*allowNameLookup=*/true);
  folly::SocketAddress bind_address;
  if (!source_ip.empty()) {
    bind_address.setFromIpPort(source_ip, 0);
    if (bind_address.getFamily() != addr.getFamily()) {
      throw std::invalid_argument(
          "MOCK_CONNECT_BIND_IPS and mock host must use the same IP family");
    }
  }
  auto backoff = connection_options.initial_backoff;
  for (int attempt = 0;; ++attempt) {
    MockConnectCallback connect_callback;
    folly::AsyncSocket::UniquePtr socket;
    try {
      auto connected = connect_callback.promise.getSemiFuture();
      evb_->runInEventBaseThreadAndWait([this,
                                         &addr,
                                         &bind_address,
                                         use_tls,
                                         &socket,
                                         &source_ip,
                                         &connect_callback,
                                         &connection_options]() {
        if (use_tls) {
          auto ssl_ctx = std::make_shared<folly::SSLContext>();
          // Benchmark-only: skip peer cert verification so example certs work.
          ssl_ctx->authenticate(/*checkPeerCert=*/false,
                                /*checkPeerName=*/false);
          ssl_ctx->setVerificationOption(
              folly::SSLContext::SSLVerifyPeerEnum::NO_VERIFY);
          // ALPN "rs" tells the server to route this TLS connection into the
          // Rocket transport (matches `RocketOverSSLNoALPN` test pattern in
          // pinned fbthrift v2026.01.05.00). Without ALPN, the server may
          // reject the connection or fall back to the header-upgrade path.
          ssl_ctx->setAdvertisedNextProtocols({"rs"});
          // Restrict the offered ciphers to AES-GCM so the connection
          // negotiates hardware AES, matching prod's cipher. Without this,
          // OpenSSL may pick ChaCha20-Poly1305, a cipher with no hardware-AES
          // path, which runs the AEAD un-accelerated.
          SSL_CTX_set_ciphersuites(
              ssl_ctx->getSSLCtx(),
              "TLS_AES_256_GCM_SHA384:TLS_AES_128_GCM_SHA256"); // TLS 1.3
          ssl_ctx->setCiphersOrThrow(
              "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:"
              "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256"); // TLS 1.2
          folly::AsyncSSLSocket::UniquePtr ssl_sock(
              new folly::AsyncSSLSocket(ssl_ctx, evb_));
          socket = std::move(ssl_sock);
        } else {
          socket.reset(new folly::AsyncSocket(evb_));
        }
        const int timeout_ms =
            static_cast<int>(connection_options.probe_timeout.count());
        if (source_ip.empty()) {
          socket->connect(&connect_callback, addr, timeout_ms);
        } else {
          socket->connect(
              &connect_callback,
              addr,
              timeout_ms,
              folly::emptySocketOptionMap,
              bind_address);
        }
      });
      // AsyncSSLSocket's connectSuccess fires after the TLS handshake.
      // Rocket must not install its read callback on a connecting socket.
      auto connected_result = std::move(connected)
                                  .within(connection_options.probe_timeout)
                                  .getTry();
      if (connected_result.hasException()) {
        std::rethrow_exception(
            connected_result.exception().to_exception_ptr());
      }
      evb_->runInEventBaseThreadAndWait([this, &socket, use_zstd]() {
        auto channel =
            apache::thrift::RocketClientChannel::newChannel(std::move(socket));
        if (use_zstd) {
          apache::thrift::CompressionConfig compressionConfig;
          compressionConfig.codecConfig().ensure().set_zstdConfig();
          channel->setDesiredCompressionConfig(compressionConfig);
        }
        client_ = std::make_unique<mock_services::MockServiceAsyncClient>(
            std::move(channel));
      });

      // Dispatch on the channel's EventBase and wait on the startup worker.
      auto response = folly::makeSemiFuture();
      evb_->runInEventBaseThreadAndWait([this, &response]() {
        response = client_->semifuture_checkReady();
      });
      auto result = std::move(response)
                        .within(connection_options.probe_timeout)
                        .getTry();
      if (result.hasException()) {
        std::rethrow_exception(result.exception().to_exception_ptr());
      }
      break;
    } catch (const std::exception& e) {
      // Destroy a pending socket on its EventBase while the callback is alive.
      evb_->runInEventBaseThreadAndWait([this, &socket]() {
        client_.reset();
        socket.reset();
      });
      if (attempt == connection_options.retries) {
        throw;
      }
      std::cerr << "WARNING: mock_services connection to " << host << ":" << port
                   << " failed: " << e.what() << "; retry " << attempt + 1
                   << "/" << connection_options.retries << " in "
                   << backoff.count() << " ms" << std::endl;
      std::this_thread::sleep_for(backoff);
      backoff = std::min(connection_options.max_backoff, backoff * 2);
    }
  }

  // Start keepalive timer if requested. Must be constructed and started
  // on the EventBase thread because AsyncTimeout is thread-affine.
  if (keepalive_interval.count() > 0) {
    evb_->runInEventBaseThreadAndWait([this, keepalive_interval]() {
      keepalive_ =
          std::make_unique<KeepaliveTimer>(evb_, this, keepalive_interval);
      keepalive_->start();
    });
  }
}

MockServicesClient::~MockServicesClient() {
  // The AsyncClient, its channel, and the keepalive timer are all
  // thread-affine to evb_. Destroy them on that thread to guarantee
  // correct cleanup even when the destructor runs from a different
  // thread (e.g., during process shutdown). cancelTimeout must precede
  // destruction or AsyncTimeout will assert.
  if (evb_ != nullptr) {
    evb_->runInEventBaseThreadAndWait([this]() {
      if (keepalive_) {
        keepalive_->cancelTimeout();
        keepalive_.reset();
      }
      if (client_) {
        client_.reset();
      }
    });
  }
}

folly::SemiFuture<std::string> MockServicesClient::dispatchByEnum(
    MethodIdx idx,
    const std::string& request,
    int32_t latency_us) {
  countersFor(evb_).real_rpcs.fetch_add(1, std::memory_order_relaxed);
  auto policy = idle_keepalive_policy_;
  if (!policy) {
    return dispatchByEnumImpl(idx, request, latency_us);
  }
  policy->requestStarted(IdleKeepalivePolicy::Clock::now());
  try {
    return dispatchByEnumImpl(idx, request, latency_us)
        .deferEnsure([policy]() {
          policy->requestFinished(IdleKeepalivePolicy::Clock::now());
        });
  } catch (...) {
    policy->requestFinished(IdleKeepalivePolicy::Clock::now());
    throw;
  }
}

folly::SemiFuture<std::string> MockServicesClient::dispatchByEnumImpl(
    MethodIdx idx,
    const std::string& request,
    int32_t latency_us) {
  // Compile-time switch over MethodIdx. Each case calls the named
  // generated semifuture_<method>() so Strobelight sees distinct
  // AsyncClient::send_<method> symbols — the whole reason we declared
  // 20 separate Thrift methods rather than a single generic call().
  switch (idx) {
    case MethodIdx::mcGet:
      return client_->semifuture_mcGet(request, latency_us);
    case MethodIdx::mcLeaseGet:
      return client_->semifuture_mcLeaseGet(request, latency_us);
    case MethodIdx::mcSet:
      return client_->semifuture_mcSet(request, latency_us);
    case MethodIdx::fetchTopKEntitiesRequest:
      return client_->semifuture_fetchTopKEntitiesRequest(request, latency_us);
    case MethodIdx::getActionStreamsRequestCompressed2:
      return client_->semifuture_getActionStreamsRequestCompressed2(
          request, latency_us);
    case MethodIdx::getObjectsFromQueries:
      return client_->semifuture_getObjectsFromQueries(request, latency_us);
    case MethodIdx::getSerializedObjects:
      return client_->semifuture_getSerializedObjects(request, latency_us);
    case MethodIdx::getStatus:
      return client_->semifuture_getStatus(request, latency_us);
    case MethodIdx::runFullyRemotePrediction:
      return client_->semifuture_runFullyRemotePrediction(request, latency_us);
    case MethodIdx::getActionStreamsCompressed2:
      return client_->semifuture_getActionStreamsCompressed2(
          request, latency_us);
    case MethodIdx::runModelMethod:
      return client_->semifuture_runModelMethod(request, latency_us);
    case MethodIdx::edsMultiGet:
      return client_->semifuture_edsMultiGet(request, latency_us);
    case MethodIdx::fetchCandidateScoreRequest:
      return client_->semifuture_fetchCandidateScoreRequest(
          request, latency_us);
    case MethodIdx::mcLeaseSet:
      return client_->semifuture_mcLeaseSet(request, latency_us);
    case MethodIdx::prefixScan:
      return client_->semifuture_prefixScan(request, latency_us);
    case MethodIdx::fetchEntityFeatures:
      return client_->semifuture_fetchEntityFeatures(request, latency_us);
    case MethodIdx::getUserConsents:
      return client_->semifuture_getUserConsents(request, latency_us);
    case MethodIdx::fciGet:
      return client_->semifuture_fciGet(request, latency_us);
    case MethodIdx::multiget:
      return client_->semifuture_multiget(request, latency_us);
    case MethodIdx::FbkeyPointGetRequest:
      return client_->semifuture_FbkeyPointGetRequest(request, latency_us);
    case MethodIdx::COUNT:
      break;
  }
  // Unreachable; defensive fallback.
  return folly::makeSemiFuture<std::string>(
      std::runtime_error("MockServicesClient::dispatchByEnum: invalid idx"));
}

void MockServicesClient::dumpKeepaliveCounters() {
  uint64_t real = 0;
  uint64_t pings = 0;
  uint64_t recent = 0;
  uint64_t busy = 0;
  uint64_t pending = 0;
  for (const auto& counters : g_mock_client_counters) {
    real += counters.real_rpcs.load(std::memory_order_relaxed);
    pings += counters.keepalives.load(std::memory_order_relaxed);
    recent += counters.recent_activity.load(std::memory_order_relaxed);
    busy += counters.real_in_flight.load(std::memory_order_relaxed);
    pending += counters.keepalive_in_flight.load(std::memory_order_relaxed);
  }
  const auto timestamp = std::chrono::duration_cast<std::chrono::milliseconds>(
      std::chrono::system_clock::now().time_since_epoch()).count();
  std::ostringstream line;
  line << "[mock_client_counters] timestamp_ms=" << timestamp
       << " pid=" << getpid() << " real_rpcs=" << real
       << " keepalives=" << pings << " postponed_recent=" << recent
       << " skipped_busy=" << busy << " skipped_pending_ping=" << pending
       << "\n";
  std::cerr << line.str();
}

} // namespace ranking
