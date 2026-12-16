<!--
Copyright (c) Meta Platforms, Inc. and affiliates.

This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
-->
# UCacheBench sizing

`ucache_bench_memory` resolves resource placeholders at runtime. Server
population then measures resident capacity and determines GET/SET ranges;
there is no manual key-range tuning step. [README.md](README.md) describes
execution, calibration, validation and artifact collection.

## Hardware and cache budget

Let `L` be affinity-visible logical CPUs, `P` distinct visible physical cores,
and `M` usable memory in MiB. Detection groups thread siblings for `P` and takes
the minimum of `MemTotal` and all finite cgroup-v2 `memory.max`/`memory.high`
limits through the current cgroup's ancestors. `M` includes local DRAM and CXL.
At least 4 GiB of usable memory is required.

`floor_to_q(x)` rounds down to a multiple of `q`; `round_up_q(x)` rounds up.
`round_nearest_q(x)` uses half-up rounding. `clamp(a,b,x)` bounds `x` to `[a,b]`.

```text
reserve_mib = min(32768, floor(M / 2))
cache_mib = floor_to_64(min(0.75 * (M - reserve_mib), 1048576))
rpc_io_threads = L
rpc_num_acceptor_threads = 4
rpc_num_cpu_worker_threads = 1
hashtable_lock_power = 24
cachelib_num_shards = 524288
```

The cache is capped at 1 TiB. Positive `memory_mb`, `hash_power` and
`rpc_io_threads` overrides win over automatic values; overriding memory also
recomputes automatic hash power. Hash power depends on cache capacity:

| Cache MiB | Hash power |
|---|---:|
| ≤65,536 | 28 |
| ≤262,144 | 29 |
| ≤524,288 | 30 |
| Larger | 31 |

NUMA interleave resolves to 1 when multiple memory nodes exist and 0 otherwise;
`server_numa_interleave` overrides it. CPU limits do not proportionally reduce
`M`: multi-instance launchers must divide memory explicitly as well as CPUs.

## Resident capacity and hit-ratio sizing

The memory job defaults to `server_warmup=1`, `population_fill_fraction=0.99`
and `population_workers=16`. Each server plans a consecutive numbered key range
against its pool's usable slabs. Object sizes are deterministic samples from
`traffic_dist.json` by default, or the selected `distribution_config`.

For key `k`, let `v(k)` be its sampled value size, `o(k)` the required CacheLib
item/key overhead, `a(k)` the smallest allocation class fitting `o(k)+v(k)`,
`S` the slab size, and `n_j` the planned items in class `a_j`:

```text
slots_per_slab_j = floor(S / a_j)
slabs_j = ceil(n_j / slots_per_slab_j)
max_slabs = floor(pool_usable_bytes * population_fill_fraction / S)
sum(slabs_j) <= max_slabs
```

Planning stops when adding the next consecutive key would exceed this slab
budget. Parallel insertion must preserve every planned key without evictions
before readiness. This handles keys, metadata, allocation rounding and
per-class slab fragmentation directly, rather than applying a payload-only
correction factor. The fill fraction leaves room for replacement SETs.

Let `K` be the verified resident key count, `b` its starting key, and `h` the
desired GET hit ratio, default 0.84:

```text
SET range: [b, b + K - 1]
GET count: G = ceil(K / h)
GET range: [b, b + G - 1]
expected GET hit ratio = K / G
```

GETs sample uniformly across `G`; SETs update only resident keys. Value size is
stable for a given key, and miss refills remain disabled. Every instance
reports its own range through the Thrift control plane. Clients wait for all
expected instances and fetch those ranges and the distribution from the server.
The ratio is conditional on GET outcomes: hits divided by hits plus misses,
not GET hits divided by all operations.

`key_count` and `key_range_factor` do not control populated-mode ranges.
The observed measurement hit ratio must still pass validation; reply failures,
evictions or a changed workload can invalidate the expected ratio. Population
currently supports DRAM-only caches and uniform selection without miss refills.

## Client processes and hosts

Let `T` be total processes, `H` client hosts, `R` processes per host and `N`
proxies per process. Default process sizing is:

```text
production:
  T = min(64, max(16, round_up_4(P / 8)))
  H = 1
  R = T

extreme:
  T = min(64, round_up_8(max(16, P / 6)))
  R = 8
  H = ceil(T / 8)
```

Runtime overrides `num_client_hosts`, `client_processes` and `client_proxies`
are honored; total processes round up to divide evenly across hosts. Increasing
hosts while retaining the total process count spreads the same load generators
across more CPU/network resources. Hardware sizing does not predict client
headroom: inspect per-process masks and pacing statistics.

SMT is substantial when `L-P >= 0.5*P`. Proxy count retains the production
connection model:

```text
without substantial SMT:       requested = max(20, P / 4)
substantial SMT, M >= 512 GiB:
  production:                 requested = P / 5
  extreme:                    requested = P / 2
other substantial SMT, P >=64: requested = 0.68 * P
other substantial SMT:        requested = max(20, 0.75 * P)

N = clamp(4, 80, round_nearest_4(requested))
```

The GiB threshold above is 524,288 MiB. Client processes divide the launcher's
allowed physical cores evenly, keeping each core's SMT siblings together.
Masks are ordered by NUMA node and L3 group and saved in `cpu-affinity.json`.
A small client may give some processes fewer cores; whole-host headroom alone
cannot rule out individual process saturation.

## Connection budget

Let `T_max` be the larger of the two presets' default total process counts.
For each preset `v`:

```text
destinations_per_process = min(13250, 11000 + 64 * P)
target_connections = min(220000, T_max * destinations_per_process)
Q_v = T_v * N_v
total_connections_v = round_up_Q_v(target_connections)
maximum_connections_v = Q_v * floor(32768 / N_v)
additional_fanout_v = total_connections_v / Q_v - 1
```

The aligned connection budget must fit the per-process 32,768-destination
limit. Runtime `total_connections` overrides use the same alignment and limit.
Each client process uses a separate temporary IPv6 source address to avoid
exhausting one address's ephemeral ports.

## Load and measurement defaults

Hardware sizing supplies a starting rate, not a capacity prediction. Runtime
starts at 10,000 logical QPS per server physical core unless `aggregate_qps`
overrides it. The per-process rate is at least the proxy count. Calibration uses
delivered QPS and CPU feedback after population and connection/process ramp;
see README for exact bands, error handling and fixed-QPS mode.

| Parameter | Default |
|---|---:|
| Client workers per process | 8 |
| Connection activation | 60 seconds |
| Process ramp | 64 seconds |
| Full-load stabilization | 60 seconds |
| Calibration sample / maximum samples | 60 seconds / 10 |
| Measurement window | 240 seconds |
| Warmup/readiness time budget | 3,600 seconds |
| Per-proxy outstanding limit | 8,192 |
| Pacing lateness limit | 500,000 μs |
| Failures until TKO | 12 |
| GET-miss refills | Disabled |
| Reliability budget | 0.2% of attempted arrivals |

The request path enables fibers, production features and reply compression
(`zstd_compress_pct=100`, level 1), disables downstream I/O
(`io_latency_us=0`), and uses `rpc_socket_max_reads_per_event=16`.
NIC setup defaults to `nic_channel_ratio=1.0`, balances IRQ handling across all
allowed NUMA/L3 groups, and reports setup failures as nonfatal warnings.

Pacing drops and client saturation are statistics, not acceptance gates.
Latency is reported without an SLA. Production calibrates at 49.5–50.5% server
process CPU and accepts 49–52%; fixed-QPS runs bypass both CPU checks.

## Offline inspection and explicit launches

`autosize.sh` remains available for inspecting sizing without launching a job:

```bash
./packages/ucache_bench/autosize.sh --variant production --aggregate-qps 1000000 --params-only
```

It uses the same resource/client topology model. Without a supplied rate,
`--params-only` refuses to emit a runnable completion-driven configuration.
`--baseline-latency-us` supplies a deliberately low seed:

```text
seed_qps = max(1, floor(0.10 * L * 1000000 / latency_us))
```

Offline or `server_warmup=0` explicit launches estimate a key range from payload
size instead of measuring resident capacity:

```text
estimated_key_count = max(1, floor(cache_mib * 1048576
                                  * key_range_factor
                                  / average_item_bytes / target_hit_ratio))
```

`average_item_bytes` comes from `set_value_size_avg` in the selected profile;
`key_range_factor` defaults to 0.90 and must lie in `(0,1]`. Positive `key_count`
overrides the runtime estimate. This formula excludes key/metadata storage and
allocation rounding, so it does not guarantee the hit ratio. Explicit client
warmup is fixed-duration; the superseded adaptive client warmup and key-range
coordination protocol are removed. Use server population for production runs.
