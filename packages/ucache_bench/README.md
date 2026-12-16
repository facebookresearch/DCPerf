<!--
Copyright (c) Meta Platforms, Inc. and affiliates.

This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
-->
# UCacheBench

UCacheBench models a distributed look-aside cache service with a CacheLib server
and open-loop mcrouter clients. The supported Benchpress job is
`ucache_bench_memory`; `production` and `extreme` are presets for that job.

## Install and run

Use dedicated bare-metal hosts: one server and one or more separate client hosts.
Install the benchmark on every host, then launch the server:

```bash
./benchpress install ucache_bench_memory
./benchpress run ucache_bench_memory -r server -k perf
```

From a source checkout, substitute `./benchpress_cli.py` for `./benchpress`.
Installation requires package-manager privileges and dependency-download access.
The source installer supports x86-64 and AArch64 on Ubuntu/Debian and
CentOS/RHEL/Fedora. It caps build parallelism at 16; set `NPROC` to lower it.

After the server's administration listener starts, Benchpress prints the command
to execute once on **each** client host. Use the printed command: it includes the
server hostname, data port, administration port, and `autosize_client=1`. For
example:

```bash
./benchpress run ucache_bench_memory -r client \
  -i '{"server_host":"SERVER","server_port":11212,"admin_port":11213,"autosize_client":1}'
```

Hosts need routable IPv6 addresses on the selected interface, connectivity to the
data/administration ports and control-plane port (12211 by default), and a
file-descriptor limit above the generated connection budget. Runtime setup
requires root privileges to create temporary per-process source addresses and
configure the NIC. Source addresses are removed on exit. The control and admin
services are unauthenticated benchmark protocols; use trusted benchmark hosts.

No manual `autosize.sh` invocation is required. The server runner detects CPU
and memory resources, resolves zero placeholders, and supplies client settings.
Positive resource and topology overrides take precedence:

```bash
./benchpress run ucache_bench_memory -r server -k perf \
  -i '{"memory_mb":65536,"rpc_io_threads":64,"num_client_hosts":2}'
./benchpress run ucache_bench_memory -r server -k perf \
  -i '{"variant":"extreme","num_client_hosts":2}'
```

`client_processes` is the total across all hosts; `client_proxies` is per process.
Production defaults to one client host. Add hosts when per-process pacing drops
or client CPU/network pressure limit delivered load. Keep the total process,
proxy and connection counts constant when testing client-host capacity.

## Population and workload discovery

The memory job enables `server_warmup=1`. A Thrift control plane tracks server
registration, population, readiness and resource heartbeats, and balances client
assignments across registered instances. Clients wait for all expected instances
to become ready, then retrieve their endpoint, object-size distribution, and
inclusive GET/SET key ranges.

Each server populates consecutive numbered keys from a random starting key,
using sizes sampled deterministically from the selected distribution. Planning
accounts for key storage, item metadata, CacheLib allocation classes and slab
rounding. The default fill fraction is 0.99 and population uses 16 workers. The
server verifies the planned resident count and zero evictions before readiness.
`SERVER_POPULATION_RESULT` reports planning and insertion times and resident keys.

SETs update the populated range. GETs sample a larger uniform range sized for
`target_hit_ratio=0.84`. Miss keys remain cold, and `refill_on_miss=0` is the
default. The benchmark uses `traffic_dist.json`; choose another profile on the
server with `distribution_config`. Clients fetch its distribution through Thrift,
so a custom profile only needs to exist on the server.

```bash
./benchpress run ucache_bench_memory -r server -k perf \
  -i '{"distribution_config":"./packages/ucache_bench/traffic_dist_v2.json","target_hit_ratio":0.84}'
```

Server population supports DRAM caches and uniform selection with GET-miss
refills disabled. `key_count` and `key_range_factor` do not determine the
populated mode's ranges. See [SIZING.md](SIZING.md) for the capacity model.

For a multi-instance experiment, launch a shared native control-plane process
with `--control_plane_only=true`, `--control_plane_port=12211`,
`--control_plane_servers=N`, `--control_server_hostname=SERVER` and
`--distribution_config=PATH`. Launch each server runner with
`--server-warmup=1 --control-plane-external=1 --control-plane-servers=N` and
unique data/admin ports. Partition server CPU and memory explicitly, and use
the same profile for every instance. Benchpress's default job starts one instance;
it does not automatically partition the host into multiple servers.

## CPU calibration and fixed QPS

After population, clients activate connections, ramp processes, and stabilize.
The server then calibrates aggregate offered logical QPS using delivered QPS and
measured CPU as feedback. Calibration samples last 60 seconds, with a maximum
of ten samples including confirmations. Two consecutive healthy samples at the
same offered rate must fall inside the calibration band before measurement.

| Preset | CPU scope | Calibration band | Measurement acceptance |
|---|---|---|---|
| Production | Server process | 49.5–50.5% | 49–52% |
| Extreme | Server process | 80–81% | 79.5–82.5% |

Process CPU includes all server threads and is normalized by elapsed wall time
and visible logical CPUs. `cpu_criterion=host` selects whole-host busy CPU,
including IRQ work and excluding idle/I/O wait. Both scopes are reported.

Clients report successful logical replies and monotonic sample timestamps.
Delivered QPS sums each client's successful replies divided by its own elapsed
sample interval. GET hits, GET misses and successful SETs each count once;
refill RPCs do not add logical operations. Corrections target the calibration
band midpoint, use square-root damping near the target, and bound changes to
0.67–1.5 times delivered QPS. Unhealthy traffic establishes an upper rate bound
and receives a recovery interval. Failure to converge withholds measurement.

The selected offered rate stays fixed during the 240-second measurement window.
Calibration and measurement CPU bounds are separate; override `target_cpu`,
`cpu_acceptance_min`, `cpu_acceptance_max`, `calibration_interval_seconds`, or
`calibration_max_steps` on the server. CPU values are fractions, not percentages.

A positive `fixed_qps` bypasses calibration and the CPU acceptance requirement:

```bash
./benchpress run ucache_bench_memory -r server -k perf \
  -i '{"fixed_qps":4000000}'
python3 packages/ucache_bench/run.py server --autosize=1 --server-warmup=1 \
  --fixed-qps=4000000 --real
```

The aggregate offered rate must divide evenly across all client processes and
provide at least one arrival per second per proxy. Use either `fixed_qps` or
`aggregate_qps`; the latter seeds calibration. Population, activation,
stabilization, measurement and client reliability validation still apply to
fixed-QPS runs. They do not qualify reproduction of the preset CPU target.

## Reliability, completion and artifacts

The default reliability budget is `max_protocol_error_rate=0.002` (0.2%):
failed replies, timeout/TKO outcomes and local rejections divided by scheduled
arrivals minus pacing drops. Set the budget on the server; the client plan
carries it to every client. `0` requires zero errors.

```bash
./benchpress run ucache_bench_memory -r server -k perf \
  -i '{"max_protocol_error_rate":0.001}'
python3 packages/ucache_bench/run.py server --autosize=1 --server-warmup=1 \
  --max-protocol-error-rate=0.001 --real
```

Pacing drops remain reported. A client is flagged as saturated above a 0.1%
pacing-drop rate, but this flag does not reject a measurement. Latency
percentiles are reported without an acceptance SLA.

Accept a calibrated experiment only when every server completes its full window,
all clients finish with conserved request accounting, CPU meets its acceptance
band, GET hit ratio lies within 82–86%, and reliability meets the configured
budget. These campaign gates require the server and client artifacts together;
a parsed server JSON alone is insufficient. Fixed-QPS runs omit the CPU gate.

The server flushes counters and `BENCHMARK_MEASUREMENT_COMPLETE` before teardown.
`server-result.json` separates measurement completion from native shutdown
status. A nonzero shutdown after a complete measurement is a warning; incomplete
windows and failures before teardown remain failures. Clients must still finish
and conserve accounting. `THRIFT_SHUTDOWN_COMPLETE` reports successful drain time.

The server's `benchmark_metrics_<id>` contains normal metrics/system specs,
`server-result.json` and `breakdown.csv`. The latter marks the exact
`main_benchmark` interval for PerfPub:

```bash
./perfpub --dir benchmark_metrics_<id>
```

Do not pass `--last-secs` or `--skip-last-secs` when using the emitted window.
Preserve `benchmarks/ucache_bench/runtime_configuration.json` and each client's
`client_run_<id>` directory, including logs, plan, `cpu-affinity.json` and
`client-health.json`, alongside server artifacts.

## Placement and advanced controls

Memory sizing includes visible local and CXL memory subject to cgroup limits.
NUMA interleave defaults on when multiple memory nodes exist; override
`server_numa_interleave` explicitly for placement experiments. Disabling
interleave does not prohibit CXL allocation. The default request path enables
production features, fibers and reply compression, with simulated downstream
I/O disabled.

`nic_channel_ratio=1.0` requests channels from the allowed CPU count, clamps to
the NIC maximum and rounds down to a power of two. Setup reports RSS distribution,
uses a host lock and skips already-matching channel counts. IRQ CPUs are balanced
across all allowed NUMA nodes and L3 groups, using physical cores before siblings.
`affinitize_iolocal_cores=1` restricts placement to the NIC-local node. Missing
tools and setup failures produce warnings and do not terminate the benchmark.
Channel, IRQ affinity and XPS changes persist after the run.

Runtime clients configure the NIC once per host. Client processes receive even
shares of the allowed physical cores, with SMT siblings kept together and
ordering by NUMA node/L3 group. `client_cpu_affinity=0` disables partitioning;
`taskset` constrains the CPU pool available to the launcher.

`autosize.sh` remains an offline inspection tool. Explicit launches with
`autosize=0` and fixed-duration client warmup with `server_warmup=0` remain
available; custom profiles must then exist on clients too. Client-side automatic
hit-ratio tuning has been replaced by server population.

Control-plane transport failures retry up to five times with fresh connections
and delays of 1, 2, 4, 8 and 10 seconds. Application errors remain terminal.
Lifecycle reports and token-based assignments are idempotent, preventing a lost
reply from consuming another assignment.
