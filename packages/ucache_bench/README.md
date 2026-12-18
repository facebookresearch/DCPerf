<!--
Copyright (c) Meta Platforms, Inc. and affiliates.

This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
-->
# UCacheBench

UCacheBench models a distributed look-aside cache service with CacheLib servers
and open-loop mcrouter clients. The Benchpress job is `ucache_bench_memory`, with
two presets:

- **Production** is the default. It targets 50% server-process CPU utilization,
  with expected whole-host utilization of 60–65%, including IRQ processing. We
  recommend two physical client hosts. One works in most cases; add clients if
  it cannot drive the desired load.
- **Extreme** targets 70% server-process CPU utilization, with expected
  whole-host utilization above 80%. It needs additional physical client hosts
  to drive enough load, with the guidance of running up to 8 client processes
  per physical client host (i.e. if the job needs 16 client processes, you
  should split them among 2 hosts).

Host utilization depends on the platform and network setup; calibration uses
server-process utilization by default.

## System requirements

### Experiment setup

Run the server and clients on separate, dedicated physical machines. Use one
server host and one or two client hosts for production; extreme may need more.
Check that the hosts have no other benchmark or heavy workload running.

### Networking

- **Local network:** Use hosts on the same local network, preferably with ping
  latency below 0.2 ms.
- **IPv6:** The automatic client launcher requires routable IPv6 addresses on
  the selected interface. The benchmark workflow below is not tested with
  IPv4-only hosts.
- **Bandwidth:** Use the following as a rough guide, based on the server's
  physical core count:

  | Physical cores | Recommended bandwidth |
  |---|---:|
  | Fewer than 50 | 10 Gbps |
  | 50–100 | 25 Gbps |
  | 100–200 | 50 Gbps |
  | More than 200 | 100 Gbps |

- **Port availability:** The following TCP ports must be unused on the server
  and reachable from every client host. Let `I` be the server instance count and
  `i` an instance index starting at zero.

  | Listener | Default port | Purpose |
  |---|---|---|
  | Cache server | `11212 + 2*i` | Serves benchmark requests. |
  | Instance administration | `11213 + 2*i` | Distributes client settings and coordinates calibration and measurement. |
  | Shared control plane | `12211` | Reports readiness and supplies key ranges and object-size distributions. |
  | Supervisor, for multiple instances | `11212 + 2*I + 1` | Gives clients the combined plan and coordinates all instances. |

  A single instance uses ports `11212`, `11213` and `12211`. Two instances also
  use `11214`, `11215` and supervisor port `11217`. Use the printed client
  command: its `admin_port` points to the supervisor for a multi-instance run.
  Port overrides are listed in [Advanced controls](#advanced-controls).

### Platform support and prerequisites

- **Architecture:** x86_64 or aarch64.
- **Operating system:** Ubuntu 22.04 or 24.04, or CentOS Stream 9 or 10.
- **Privileges:** Run installation and the benchmark as root. The launcher
  configures networking, source addresses and CPU affinity.
- **Tools:** `ip`, `ethtool` and `numactl`. Missing NIC tuning tools or failed NIC
  setup produce warnings and do not stop the benchmark.
- **Downloads:** Installation needs access to GitHub and dependency downloads.

### Resource requirements

- At least 4 GiB of usable memory on the server. The runner sizes the cache from
  local and CXL memory, subject to cgroup limits.
- Enough memory and disk space to build and retain the benchmark dependencies.
  Installation caps compilation at 16 jobs; set `NPROC` to a smaller value on
  hosts with limited memory.
- A file descriptor limit above the generated connection budget on every host,
  for example `ulimit -n 1000000`.

## Install and run

From the DCPerf root, install the benchmark on the server and every client host:

```bash
./benchpress_cli.py install ucache_bench_memory
```

The network interface defaults to `eth0`. If a host uses a different interface,
explicitly set `interface_name` on that host. The examples below use `enP8s6`;
replace it with the interface name on each server or client host.

Start the server. This example uses the production preset and two client hosts:

```bash
./benchpress_cli.py run ucache_bench_memory -r server -k perf \
  -i '{"num_client_hosts":2,"interface_name":"enP8s6"}'
```

Benchpress prints a command to run once on **each** client host. Copy that
command to each client host and set `interface_name` for its network interface;
the ports depend on the number of server instances. For example, for a
single-instance run with default ports and client interface `enP8s6`:

```bash
./benchpress_cli.py run ucache_bench_memory -r client \
  -i '{"server_host":"SERVER","server_port":11212,"admin_port":11213,"autosize_client":1,"interface_name":"enP8s6"}'
```

The server detects CPU and memory resources, starts its instances, populates
their caches and supplies the client configuration. No manual `autosize.sh`
invocation is needed. See [SIZING.md](SIZING.md) for the formulas.

## Advanced controls

Pass job parameters with `-i` as a JSON object. Set workload and sizing controls
on the **server**; clients launched with `autosize_client=1` will fetch that plan.
Client-host NIC tuning and CPU placement will be configured on each client.

The tables in this section list all parameters in the `ucache_bench_memory` job.
Defaults refer to default values defined for the Benchpress job, which can differ
from direct `run.py` CLI defaults.
Where `0` or `-1` means automatic, the description gives the effective default.

### Preset, instances and cache resources

| Server parameter | Default | Description |
|---|---|---|
| `variant` | `production` | Select `production` or `extreme`. |
| `autosize` | `1` | Automatically detect resources and generate the client plan; `0` uses manual explicit settings. |
| `server_instances` | `0` (auto) | Larger of one instance per 128 physical cores, rounded up, and one per CPU-bearing NUMA node. A positive value sets the count. |
| `num_client_hosts` | `0` (auto) | One or two host for production; extreme derives the count from its client processes. We recommend explicitly setting `2` for production. Supports up to eight hosts. |
| `client_processes` | `0` (auto) | Total client processes across hosts, up to 64. |
| `client_proxies` | `0` (auto) | mcrouter proxies per process, sized to retain the connection model. |
| `total_connections` | `0` (auto) | Total TCP connections; a manual override must divide evenly across processes and proxies. |
| `memory_mb` | `0` (auto) | Total cache budget in MiB, divided among instances. Includes local and CXL memory. |
| `hash_power` | `0` (auto) | Hash table size exponent, sized from each instance's cache budget. An override applies per instance. |
| `server_numa_interleave` | `-1` (auto) | Interleave across memory nodes when more than one exists; `0` disables it and `1` enables it. |
| `rpc_io_threads` | `0` (auto) | I/O threads per instance; defaults to its visible logical CPU count. |
| `rpc_io_threads_multiplier` | `1.0` | Multiplier for native automatic I/O-thread sizing. Autosized runs pass an explicit count, so this does not change them. |
| `rpc_num_acceptor_threads` | `4` | Connection acceptor threads per instance. |
| `rpc_num_cpu_worker_threads` | `1` | Thrift CPU worker threads per instance. |

For an extreme run:

```bash
./benchpress_cli.py run ucache_bench_memory -r server -k perf \
  -i '{"variant":"extreme","num_client_hosts":4}'
```

For two instances sharing a 64 GiB cache budget, with 64 I/O threads each:

```bash
./benchpress_cli.py run ucache_bench_memory -r server -k perf \
  -i '{"server_instances":2,"memory_mb":65536,"rpc_io_threads":64,"num_client_hosts":2}'
```

### Calibration and fixed QPS

CPU values are fractions: `0.50` means 50%. `target_cpu` is the **lower edge** of
the calibration band, which is one percentage point wide. Measurement bounds
are separate.

Process CPU includes all server threads, normalized by elapsed time and the
instance's visible logical CPUs. Whole-host CPU also includes IRQ processing
and other processes, excluding idle time and I/O wait.

| Preset | Calibration band | Measurement bounds |
|---|---|---|
| Production | 49.5–50.5% process CPU | 49–52% |
| Extreme | 69.5–70.5% process CPU | 69–72% |

| Server parameter | Default | Description |
|---|---|---|
| `auto_calibrate` | `1` | Tune offered QPS before measurement to reach target CPU load. `0` keeps the starting rate and skips CPU acceptance. |
| `aggregate_qps` | `0` (auto) | Initial aggregate offered QPS; defaults to 10,000 per server physical core. Calibration can change it. |
| `fixed_qps` | `0` (disabled) | A positive aggregate offered QPS number here disables calibration and CPU acceptance. |
| `cpu_criterion` | `process` | Calibrate against server-process CPU, or `host` busy CPU including IRQ work. Multi-instances run requires `process`. |
| `target_cpu` | `0` (preset) | Calibration lower edge: `0.495` for production, `0.695` for extreme. |
| `cpu_acceptance_min` | `0` (auto) | Measurement lower bound: `target_cpu - 0.005`. |
| `cpu_acceptance_max` | `0` (auto) | Measurement upper bound: `target_cpu + 0.025`. |
| `calibration_interval_seconds` | `60` | Duration of each calibration sample, at least five seconds. |
| `calibration_max_steps` | `10` | Maximum samples, including confirmations; supports 1–16. Convergence needs two consecutive healthy samples. |
| `duration_seconds` | `240` | Final measurement duration in seconds. |
| `process_ramp_seconds` | `0` (auto: `64`) | Spread client-process starts over this many seconds. |
| `full_load_stabilization_seconds` | `0` (auto: `60`) | Wait at full load before calibration or measurement. |
| `timeout_seconds` | `7200` | Overall client-coordination budget. Autosizing extends it if needed for population, calibration and measurement. |

Run at a fixed aggregate offered rate of four million QPS:

```bash
./benchpress_cli.py run ucache_bench_memory -r server -k perf \
  -i '{"fixed_qps":4000000,"num_client_hosts":2}'
```

The rate must divide evenly across the resolved total client-process count and
provide at least one arrival per second per proxy. Population, stabilization
and reliability checks still run. A fixed-QPS result does not establish that
the preset's CPU target was reached.

To change calibration and measurement bounds independently:

```bash
./benchpress_cli.py run ucache_bench_memory -r server -k perf \
  -i '{"target_cpu":0.495,"cpu_acceptance_min":0.49,"cpu_acceptance_max":0.52,"calibration_interval_seconds":60,"calibration_max_steps":10,"num_client_hosts":2}'
```

For a single-instance experiment targeting 60–61% whole-host CPU:

```bash
./benchpress_cli.py run ucache_bench_memory -r server -k perf \
  -i '{"server_instances":1,"cpu_criterion":"host","target_cpu":0.60,"cpu_acceptance_min":0.60,"cpu_acceptance_max":0.62,"num_client_hosts":2}'
```

**NOTE**: full-host CPU target can be harder to converge because of noisy
background services and volatile IRQ & I/O shares. Please stop background
services as many as possible if you choose this criteria.

### Population, traffic and protocol errors

| Server parameter | Default | Description |
|---|---|---|
| `server_warmup` | `1` | Populate caches on the server before accepting benchmark load. Multiple instances require this. |
| `distribution_config` | `./packages/ucache_bench/traffic_dist.json` | Traffic mix and object-size distribution for population and clients load generation. |
| `target_hit_ratio` | `0.84` | Desired GET hit ratio, used to derive the GET range from resident capacity. |
| `population_workers` | `16` | Parallel cache-population workers per instance. |
| `population_fill_fraction` | `0.99` | Fraction of usable pool space available to the population plan. |
| `warmup_seconds` | `3600` | Client readiness/warmup budget; population normally finishes earlier. |
| `refill_on_miss` | `0` | Disable GET-miss refills. Server population requires this setting. |
| `key_count` | `0` (auto) | Key-range override for client-populated runs (`server_warmup=0`); unused with server-side population. |
| `key_range_factor` | `0.90` | Payload-based key-sizing factor for client-populated runs; unused with server-side population. |
| `max_protocol_error_rate` | `0.002` | Maximum failed-request fraction: `0.002` is 0.2%, `0` requires zero errors. Sent to all clients. |

For a stricter 0.1% protocol-error budget:

```bash
./benchpress_cli.py run ucache_bench_memory -r server -k perf \
  -i '{"max_protocol_error_rate":0.001,"num_client_hosts":2}'
```

If you wish to run by directly executing `run.py`, supply runner arguments use
hyphens, for example `--max-protocol-error-rate=0.001`. Run
`python3 packages/ucache_bench/run.py server --help` or
`python3 packages/ucache_bench/run.py client --help` to inspect them.

### Ports and coordination

| Server parameter | Default | Description |
|---|---|---|
| `port` | `11212` | First cache-server port; subsequent instances advance by two. |
| `admin_port` | `0` (auto) | Single-instance administration port, or multi-instance supervisor port. Instance administration ports in a group remain data port plus one. |
| `control_plane_port` | `12211` | Shared Thrift control-plane port. |
| `control_plane_servers` | `1` | Expected registrations for an explicitly managed control plane; the multi-instance runner sets this to its instance count. |
| `control_plane_external` | `0` | Start the control plane automatically; `1` uses an existing service. |
| `num_clients` | `0` (auto) | Expected client processes per instance. With autosizing, must match the generated process count. |

### CPU placement and NIC tuning

The launcher divides allowed physical cores evenly among client processes and
server instances, keeping SMT siblings together. Use `taskset` to restrict the
CPU pool; select CPU IDs appropriate for your host's topology. For example:

```bash
# Server host
taskset -c 0-63 ./benchpress_cli.py run ucache_bench_memory -r server -k perf \
  -i '{"server_instances":1,"server_numa_interleave":0,"num_client_hosts":2}'

# Each client host: retain the endpoint values from the printed command.
taskset -c 0-63 ./benchpress_cli.py run ucache_bench_memory -r client \
  -i '{"server_host":"SERVER","server_port":11212,"admin_port":11213,"autosize_client":1}'
```

Disabling interleave does not restrict allocation to local DRAM. Use an OS memory
policy such as `numactl --membind` if you need a specific memory node.

| Parameter | Default | Description |
|---|---|---|
| `client_cpu_affinity` (client) | `1` | Divide allowed cores among client processes; `0` lets them share the CPU pool. |
| `nic_channel_ratio` (both) | `1.0` | Request NIC channels from allowed logical CPU count, capped by NIC support and rounded down to a power of two. `0` skips NIC tuning. |
| `interface_name` (both) | `eth0` | Interface for NIC tuning; the server also includes it in the client plan for source addresses. |
| `affinitize_iolocal_cores` (both) | `0` | Balance IRQ cores across allowed NUMA nodes and L3 groups; `1` restricts them to the NIC-local NUMA node. |
| `hard_binding` (server) | `0` | Set per-queue XPS masks as well as IRQ affinity. |
| `cpu_pinning_enabled` (server) | `0` | Enable native server I/O-thread pinning within the instance CPU mask. |
| `cpu_pinning_avoid_irqs` (server) | `1` | Exclude NIC IRQ CPUs from native thread pinning. |
| `cpu_pinning_network_interface` (server) | `eth0` | Interface used to identify IRQ CPUs for thread pinning. |
| `cpu_pinning_physical_cores_only` (server) | `0` | Skip SMT siblings during native thread pinning when enabled. |
| `cpu_pinning_exclusive` (server) | `0` | Pin each I/O thread to a single CPU when enabled. |
| `cpu_pinning_reduce_threads` (server) | `1` | Reduce I/O threads to the eligible CPU count when pinning is enabled. |

NIC tuning runs once per host, balances RSS queues, and skips channel changes
when the count already matches. Missing tools or setup failures produce warnings.
NIC channel, IRQ-affinity and XPS changes remain in place after the run.

### Cache and request processing

These server parameters change the workload or CacheLib configuration. Keep
them unchanged when comparing hosts with the same preset.

| Server parameter | Default | Description |
|---|---|---|
| `pool_name` | `default` | CacheLib pool name. |
| `hashtable_lock_power` | `0` (auto: `24`) | Hash-table lock count exponent. |
| `cachelib_num_shards` | `0` (auto: `524288`) | CacheLib shard count. |
| `min_alloc_size` | `64` | Minimum allocation-class size in bytes. |
| `lru_rebalance_interval_sec` | `1` | Slab rebalancing interval in seconds. |
| `lru_rebalancing_hits_min_age_sec` | `60` | Minimum LRU tail age for reducing a class's slabs. |
| `lru_rebalancing_hits_max_age_sec` | `7200` | Maximum LRU tail age for adding slabs to a class. |
| `lru_hits_victim_by_free_mem` | `0` | Use free memory for rebalancing victim selection when enabled. |
| `mm_lru_refresh_time` | `60` | Seconds before a hit attempts another LRU promotion. |
| `mm_lru_refresh_ratio` | `0.0` | Derive refresh time from tail age instead; `0` disables this. |
| `mm_try_lock_update` | `1` | Skip an LRU promotion when its lock is contended. |
| `mm_update_on_read` | `1` | Promote cache entries on reads. |
| `mm_update_on_write` | `0` | Promote cache entries on writes. |
| `rpc_socket_max_reads_per_event` | `16` | Maximum socket reads per event-loop iteration. |
| `enable_fibers` | `1` | Use fibers for request processing. |
| `fiber_stack_size` | `65536` | Fiber stack size in bytes. |
| `fiber_max_pool_size` | `1000` | Maximum cached free fibers. |
| `fiber_pool_resize_period_ms` | `1000` | Fiber-pool resize interval; `0` disables resizing. |
| `production_features` | `1` | Enable key construction, access checks, statistics and timestamps. |
| `zstd_compress_pct` | `100` | Percentage of hit replies whose values are compressed. |
| `zstd_level` | `1` | Zstd compression level. |
| `zstd_dict_size` | `65536` | Synthetic compression dictionary size in bytes. |
| `io_latency_us` | `0` | Simulated downstream I/O delay per request; `0` disables it. |
| `cpu_work_us` | `0` | Simulated CPU work per request in microseconds. |
| `cpu_overhead_level` | `0` | Extra CPU-overhead simulation level; `0` disables it. |
| `bucket_lock_power` | `0` | Additional request bucket-lock count exponent; `0` disables these locks. |
| `perf_record_delay` | `120` | Delay before function profiling when `DCPERF_PERF_RECORD=1` is set. |
| `verbose` | `0` | Enable detailed runner logging. Available on both roles. |

### Client connection and standalone controls

For normal runs, use the printed client command. Connection, NIC and placement
settings are taken from that command; `autosize_client=1` fetches the workload
settings from the server.

| Client parameter | Default | Description |
|---|---|---|
| `autosize_client` | `0` | Set to `1` to fetch the server plan and launch all processes for this host. |
| `server_host` | Required | Server hostname from the printed command. |
| `server_port` | `11212` | Initial cache-server port from the printed command. |
| `admin_port` | `0` | Administration or supervisor port from the printed command. |

The following parameters apply to **standalone clients** (`autosize_client=0`).
They are not overrides to the fetched server plan. Their job defaults differ
from the runtime plan; the latter uses eight workers, 8,192 outstanding requests
per proxy, a 500,000 μs lateness limit and 5,000 ms RPC timeouts.

| Client parameter | Standalone default | Description |
|---|---|---|
| `duration_seconds` | `60` | Measurement duration in seconds. |
| `warmup_seconds` | `10` | Client warmup duration in seconds. |
| `num_proxies` | `0` (auto) | mcrouter proxy threads per process. |
| `num_threads` | `0` (auto) | Request-generator workers per process. |
| `open_loop_qps` | `0` | Offered QPS per process; `0` selects completion-driven traffic. |
| `open_loop_refill_on_miss` | `0` | Issue refill SETs after GET misses when enabled. |
| `open_loop_max_outstanding` | `256` | Outstanding-request cap per proxy in open-loop mode. |
| `open_loop_max_lateness_us` | `1000` | Drop scheduled arrivals later than this limit in microseconds. |
| `lane_phase_stagger_us` | `0` | Spread request lanes' initial arrivals over this many microseconds. |
| `max_inflight` | `1` | Concurrent requests for completion-driven traffic. |
| `additional_fanout` | `0` | Additional connections per proxy to the server. |
| `num_connections` | `0` | Explicit TCP-connection target; `0` uses proxy/fanout settings. |
| `connection_ramp_seconds` | `10` | Connection activation interval; `0` disables the ramp. |
| `process_ramp_seconds` | `0` | Spread coordinated process starts over this many seconds. |
| `warmup_adaptive_load` | `1` | Adjust completion-driven load during client warmup. |
| `warmup_initial_inflight` | `2` | Starting concurrency for adaptive client warmup. |
| `warmup_max_inflight` | `0` | Maximum warmup concurrency; `0` uses `max_inflight`. |
| `use_same_thread_client` | `1` | Create RPC clients on the same thread as request generation. |
| `auto_concurrency` | `0` | Enable automatic completion-driven concurrency discovery. |
| `ramp_seconds` | `30` | Concurrency-discovery interval in seconds. |
| `target_utilization` | `1.0` | Fraction of discovered peak concurrency to use. |
| `key_count` | `100000` | Number of keys in the standalone key range. |
| `value_size_min` | `64` | Minimum value size in bytes without a traffic profile. |
| `value_size_max` | `1024` | Maximum value size in bytes without a traffic profile. |
| `get_ratio` | `0.9` | GET fraction without a traffic profile. |
| `use_distribution` | `0` | Use a traffic profile when enabled. |
| `distribution_config` | Empty | Client-local traffic-profile path. |
| `zipfian` | `0` | Enable Zipfian key selection. |
| `zipfian_skew` | `0.99` | Zipfian skew when enabled. |
| `hot_key_ratio` | `0.0` | Fraction of keys in the hot set. |
| `connection_timeout_ms` | `1000` | Connection timeout in milliseconds. |
| `send_timeout_ms` | `1000` | RPC timeout in milliseconds. |
| `security_mech` | `plain` | mcrouter connection security mechanism. |
| `enable_random_source_ip` | `0` | Enable additional source addresses for connection fanout. |
| `failures_until_tko` | `0` | Consecutive failures before marking a destination unavailable; `0` uses mcrouter's default of three. The runtime plan uses 12. |

## UCacheBench Workflow

### Server startup

The runner starts one instance per 128 physical cores, rounded up, or per
CPU-bearing NUMA node, whichever gives more instances. Memory-only CXL nodes
do not add instances. Instances share the cache budget and receive separate
CPU groups. One control plane serves the whole group.

### Cache population

Each instance fills its cache with consecutive numbered keys from a random
starting key. Value sizes come from `traffic_dist.json`; the population plan
accounts for keys, metadata, allocation classes and slab rounding. Population
uses 16 workers and 99% of usable pool space, then verifies the resident count
and zero evictions before reporting readiness.

### Client startup

Each client host fetches its process plan and waits until all servers are ready.
Clients then retrieve their assigned server, key ranges and object-size
distribution. SETs update populated keys; GETs sample a larger range sized for
84% hits. Misses are not refilled.

### Calibration and measurement

Clients activate connections, ramp their processes and stabilize at full load.
Each server adjusts offered QPS using delivered QPS and its own CPU utilization
as feedback. Calibration uses 60-second samples, up to ten steps. Two
consecutive healthy samples at the same rate must meet the preset's calibration
band. All instances then begin a shared 240-second measurement at a fixed
offered rate. The runner collects results and cleans up the processes.

## Reliability, completion and artifacts

The default reliability gate allows a **protocol error rate of at most 0.2%**
of attempted requests. Errors include failed replies, timeouts, requests to
destinations marked unavailable, and local rejections. Pacing drops and latency
percentiles are reported separately; neither has an acceptance gate.

Measurement completion and shutdown status are reported separately. A shutdown
failure after a valid, complete measurement is a warning and preserves the
results.

### Example JSON report

This is an excerpt from `server-result.json` for an accepted two-instance
production run on December 17, 2026:

```json
{
  "qps": 4780876.9,
  "duration_seconds": 240,
  "process_cpu_percent": 50.4443119,
  "hit_ratio_percent": 83.99812973946426,
  "measurement_complete": true,
  "cpu_acceptance_passed": true,
  "client_accounting_passed": true,
  "reliability": {
    "scheduled": 1147411200,
    "dropped": 187,
    "attempted": 1147411013,
    "protocol_errors": 0,
    "protocol_error_rate": 0.0,
    "max_protocol_error_rate": 0.002,
    "accounting_valid": true,
    "reliability_passed": true
  },
  "accepted": true,
  "shutdown": {
    "warning": false
  }
}
```

### Result artifacts

Benchpress creates a `benchmark_metrics_<id>/` folder on each host. The server
folder contains the combined results and, for multi-instance runs, each
instance's logs and settings.

| Artifact | How to use it |
|---|---|
| `ucache_bench_memory_metrics_*.json` | Review parsed benchmark results, job arguments and completion status. |
| `ucache_bench_memory_system_specs_*.json` | Compare CPU, memory, kernel and OS configurations between hosts. |
| `server-result.json` | Review combined QPS, hit ratio, process CPU, client health, reliability and shutdown status for a multi-instance run. A single-instance report contains completion and shutdown details alongside the parsed metrics. |
| `breakdown.csv` | Identify the measurement interval and align telemetry with benchmark load. |
| `runtime_configuration.json` or `servers/runtime_configuration.json` | Check resolved sizing, ports and client settings rather than only the supplied overrides. |
| `server_output.log`, `control_plane.log`, or their copies under `servers/` | Investigate population, registration and readiness problems. |
| `client_instructions.txt` | Recover the client command and expected number of hosts. |
| `servers/instances/<index>/` | Compare instance CPU masks, runner logs, server output, resolved configuration and results. |
| `servers/coordinator_events.jsonl` | Trace per-instance calibration progress and coordinated-start delays. |
| Performance-hook `*.log` and `*.csv` files | Compare host CPU breakdown, frequency, memory, network traffic and `perf stat` counters. Vendor-specific PMU and power metrics depend on platform support. |
| `perf.data`, when function profiling is enabled | Identify expensive functions with `perf report`. |
| `overall-metrics.csv`, after running PerfPub | Review a summary of QPS, host CPU, memory, network and available microarchitecture metrics. |

On each client, also retain `benchmarks/ucache_bench/client_run_<id>/`. It is
separate from `benchmark_metrics_<id>/` and contains `plan.json`,
`cpu-affinity.json`, `client-health.json` and per-process logs. Use these to
check placement, saturation, protocol errors and tail latency. Collect them
alongside the server artifacts when investigating an unsuccessful run.

Generate the performance summary from the DCPerf root:

```bash
python3 perfpub/perfpub.py --dir benchmark_metrics_RUN_ID
```

Replace `benchmark_metrics_RUN_ID` with the server artifact directory. PerfPub
uses `breakdown.csv` to select the measurement interval, so no `--last-secs` or
`--skip-last-secs` override is needed.
