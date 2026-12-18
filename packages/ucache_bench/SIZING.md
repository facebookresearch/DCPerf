<!--
Copyright (c) Meta Platforms, Inc. and affiliates.

This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
-->
# UCacheBench sizing

The runner sizes resources from the server's CPU and memory configuration,
then populates each cache to determine its resident key count. Clients use that
count to select a GET range for the desired hit ratio.

This document explains those calculations. For commands, parameter defaults
and overrides, see [Advanced controls in README.md](README.md#advanced-controls).

## Hardware and cache budget

Sizing uses the resources visible to the server runner:

| Symbol | Meaning |
|---|---|
| `L` | Logical CPUs allowed by the runner's CPU affinity. |
| `P` | Physical cores represented by those CPUs, counting SMT siblings once. |
| `M` | Usable memory in MiB, including local DRAM and CXL. |

`M` is the smaller of `MemTotal` and any finite cgroup-v2 `memory.max` or
`memory.high` limit in the current cgroup or its ancestors. At least 4 GiB is
required. Restricting CPU affinity does not reduce the memory budget.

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

The cache is capped at 1 TiB. Hash power depends on cache capacity:

| Cache MiB | Hash power |
|---|---:|
| ≤65,536 | 28 |
| ≤262,144 | 29 |
| ≤524,288 | 30 |
| Larger | 31 |

NUMA interleave is enabled when more than one memory node exists. Positive
resource overrides replace the automatic values. An explicit cache budget also
recomputes automatic hash power.

## Automatic instance count

Let `C` be the number of NUMA nodes containing affinity-visible CPUs; memory-only
nodes are excluded. The default instance count is:

```text
I = max(ceil(P / 128), C)
```

Instances receive separate, balanced physical-core groups, with SMT siblings
kept together. The total cache budget is split evenly among instances. Each
instance gets hash power based on its share and one I/O thread per visible
logical CPU.

Overrides have the same scope: `memory_mb` is the **total** cache budget;
`hash_power` and `rpc_io_threads` apply to **each instance**.

After client sizing, total processes `T` round up to a multiple of client hosts
`H` times instances `I`. Each instance receives `T/I` processes; each client
host launches `T/H` processes across all instances. Proxy counts and fanout stay
the same. A fixed aggregate QPS must divide evenly across the final process
count. Instances calibrate separately, then share one measurement window.

## Resident capacity and hit-ratio sizing

Each server plans a consecutive numbered key range against its pool's usable
slabs. It uses 99% of that space and 16 population workers by default. Object
sizes are deterministic samples from `traffic_dist.json`, so a given key keeps
the same value size during population and subsequent SETs.

For key `k`, let `v(k)` be its sampled value size, `o(k)` the required CacheLib
item/key overhead, `a(k)` the smallest allocation class fitting `o(k)+v(k)`,
`S` the slab size, and `n_j` the planned items in class `a_j`:

```text
slots_per_slab_j = floor(S / a_j)
slabs_j = ceil(n_j / slots_per_slab_j)
max_slabs = floor(pool_usable_bytes * population_fill_fraction / S)
sum(slabs_j) <= max_slabs
```

Planning stops when the next key would exceed the slab budget. The server
inserts the planned keys, then verifies their count and zero evictions before
reporting readiness. This accounts for key storage, metadata, allocation
rounding and unused space within slabs. The remaining 1% leaves room for
replacement SETs.

Let `K` be the verified resident key count, `b` its starting key, and `h` the
desired GET hit ratio, default 0.84:

```text
SET range: [b, b + K - 1]
GET count: G = ceil(K / h)
GET range: [b, b + G - 1]
expected GET hit ratio = K / G
```

GETs sample uniformly across `G`; SETs update only resident keys, and miss
refills are disabled. For example, 840,000 resident keys give a GET range of
1,000,000 keys at an 84% target. Hit ratio means GET hits divided by hits plus
misses, excluding SETs and failed requests. Each instance supplies its own
ranges and object-size distribution through the control plane.

`key_count` and `key_range_factor` are unused with server population. This
method applies to the memory-cache workload with uniform GET selection and
no miss refills. The observed hit ratio is still reported for each measurement.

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

Production defaults to one client host; the recommended two-host setup is an
explicit override. Extreme derives its host count from eight processes per
host.

An explicit process count must divide evenly across client hosts. Automatic
counts round up when needed. Adding hosts while retaining the total process
count spreads the same load generators across more CPU and network resources.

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

The 512 GiB threshold is 524,288 MiB. Client processes divide the launcher's
allowed physical cores evenly, keeping SMT siblings together and balancing
across NUMA nodes and L3 groups. Inspect `cpu-affinity.json` and per-process
pacing statistics to check whether clients have enough CPU resources.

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
limit. An explicit `total_connections` must already be divisible by the total
process count times the proxy count and fit the same destination limit;
automatic connection budgets round up when needed. Each client process uses a
separate temporary IPv6 source address, which the launcher removes during cleanup.

## Starting QPS and calibration

The initial aggregate rate is 10,000 logical QPS per server physical core,
rounded down to divide across client processes. Each process gets at least one
arrival per second per proxy. `aggregate_qps` replaces this seed; it does not
disable calibration.

After population and client stabilization, calibration uses delivered QPS and
measured CPU to adjust the offered rate. It targets the midpoint of a
one-percentage-point band: 50% process CPU for production and 70% for extreme.
The selected rate remains fixed during measurement. See
[Calibration and fixed QPS](README.md#calibration-and-fixed-qps) for bounds,
sample duration, step limits and fixed-rate experiments.

## Offline estimates

`autosize.sh` can print a sizing estimate without launching a benchmark. It is
optional; normal runs perform sizing automatically.

```bash
./packages/ucache_bench/autosize.sh --variant production --aggregate-qps 1000000 --params-only
```

The script uses the same resource and client formulas. `--params-only` needs
a supplied rate to print runnable client settings. Alternatively,
`--baseline-latency-us` provides a low starting rate:

```text
seed_qps = max(1, floor(0.10 * L * 1000000 / latency_us))
```

Without server population (`server_warmup=0`), the runner estimates the key
range from average payload size:

```text
estimated_key_count = max(1, floor(cache_mib * 1048576
                                  * key_range_factor
                                  / average_item_bytes / target_hit_ratio))
```

`average_item_bytes` is `set_value_size_avg` in the selected profile.
`key_range_factor` defaults to 0.90; a positive `key_count` overrides the
estimate. This formula excludes keys, metadata and allocation rounding, so it
does not guarantee the desired hit ratio. Use server population for production
runs.
