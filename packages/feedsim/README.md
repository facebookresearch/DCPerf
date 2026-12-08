<!--
Copyright (c) Meta Platforms, Inc. and affiliates.

This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
-->
# FeedSim

FeedSim is a benchmark that represents the aggregation and ranking workloads
in production recommendation systems. It searches for the maximum QPS the
system can sustain while keeping p95 latency ≤ **700 ms**. Though it's possible
that on some platforms the CPU gets saturated before latency hitting the SLA.

The current recommended job is **`feedsim_dlrm`** (v2). It automatically sizes
NUMA-local aggregator instances with real DLRM inference, out-of-process
`mock_services` RPC fanout over TLS + ZSTD, feature extraction and story
processors modules. Data used in the request flow is backed by the Silesia corpus
to ensure representative in compressibility. Because we replaced the fixed 200ms
sleep with hundreds of concurrent real RPC communication to the `mock_services`
module, the tail latency SLA is increased from 500ms to 700ms accordingly.

Because of the fundamental change in software architecture and threading model,
the legacy PageRank-based v1 job will not be supported here. If you would like to
run it, please check out the [main branch](https://github.com/facebookresearch/DCPerf/tree/main/packages/feedsim)
for Github users or the `v1` folder under the DCPerf root for internal users.

For the software architecture and request control/data flow of v2, see
[ARCHITECTURE_v2.md](ARCHITECTURE_v2.md).

## Recommended job — `feedsim_dlrm`

### Install

```
./benchpress_cli.py install feedsim_dlrm
```

The installer downloads and builds folly, fbthrift, wangle, fizz, mvfst,
LibTorch, the Silesia compression corpus, the DLRM TorchScript model, and
the FeedSim binaries. It runs ~30 minutes on a fresh host.

On memory-constrained hosts (e.g. machines with less than 1GB per core), we
recommend that you cap the build parallelism to avoid OOM, for example:

```
taskset -c 0-15 ./benchpress_cli.py install feedsim_dlrm
```

### Run

```
./benchpress_cli.py run feedsim_dlrm
```

`feedsim_dlrm` and `feedsim_autoscale_dlrm` use the same automatic sizing:
`ceil(node_physical_cores / 128)` instances on each CPU-bearing NUMA node.
Every available CPU NUMA node has at least one independent instance. See
[Multi-instance sizing](#multi-instance-sizing) for placement and overrides.

The runner searches for the QPS that keeps 95th-percentile end-to-end
latency at or below **700 ms**. When it converges it runs a final 5-minute
steady-state pass at that QPS; collect telemetry (perf, mpstat, µarch
counters) during that final window. We expect the total wall-clock runtime
to be around 30 minutes.

Please make sure to turn CPU turbo-boost on before starting, or FeedSim may
fail to converge and report a low QPS.

On **high-performance ARM cores** the default driver depth (`depth=1`) often
caps the offered load below what the server can sustain — the run can finish
with CPU at only 80–90% and p95 latency well under the SLA, understating the
hardware's true capacity. In that case, rerun with `depth=2`:

```
./benchpress_cli.py run feedsim_dlrm -i '{"depth": 2}'
```

See [Driver depth](#driver-depth-fixing-cpulatency-under-utilization) for
details on when and how to tune this.

### Result report

After the run finishes, benchpress prints a JSON result. Example from a
176-logical-CPU (88-physical-core) x86 host (256 GB RAM):

```json
{
  "benchmark_args": [
    "--depth=1"
  ],
  "benchmark_name": "feedsim_dlrm",
  "machines": [
    {
      "cpu_architecture": "x86_64",
      "cpu_model": "<CPU-name>",
      "hostname": "<server-hostname>",
      "kernel_version": "6.13.2-0_fbk8_0_g8695f611147d",
      "mem_total_kib": "263374740 KiB",
      "num_cpus_usable": 176,
      "num_logical_cpus": "176",
      "os_distro": "centos",
      "os_release_name": "CentOS Stream 9",
      "threads_per_core": "2"
    }
  ],
  "metadata": {
    "L1d cache": "2.8 MiB (88 instances)",
    "L1i cache": "2.8 MiB (88 instances)",
    "L2 cache": "88 MiB (88 instances)",
    "L3 cache": "176 MiB (11 instances)"
  },
  "metrics": {
    "1": {
      "final_achieved_qps": 278.84,
      "final_latency_msec": 644.04,
      "final_requested_qps": 281.03
    },
    "is_fixed_qps": 0,
    "max_qps": 278.84,
    "min_qps": 278.84,
    "overall": {
      "average_latency_msec": 644.04,
      "final_achieved_qps": 278.84,
      "final_requested_qps": 281.03
    },
    "score": 4.8919,
    "spawned_instances": "1",
    "successful_instances": 1,
    "target_latency_msec": "700",
    "target_percentile": "95p"
  },
  "run_id": "d8c6a288",
  "timestamp": 1782368295
}
```

`benchmark_args` lists only the arguments the job sets explicitly (`-n 1`
for single-instance, plus the driver `--depth`). The full calibrated recipe —
DLRM batch size, feature-extractor/story-processor settings, mock_services
RPC fanout, ZSTD fractions, etc. — is baked into the defaults of `run.sh`
and the `LeafNodeRank` command line, so it no longer appears here. To inspect
those defaults run `./benchmarks/feedsim/run.sh -h`, and to override any of
them use the [`feedsim_dlrm_custom`](#customized-runs--feedsim_dlrm_custom)
job.

Key fields are in `metrics.overall`:

- `final_achieved_qps` — the primary performance number. Max QPS the host
  sustained with p95 ≤ 700 ms.
- `average_latency_msec` — the observed p95 at that QPS. The latency number
  can be around or below `target_latency_msec` (700) for a converged run.
  This field is called "average" because it's the average of p95 latency
  values observed from all benchmark instances (which will be discussed later).
  It itself still indicates the tail p95 latency.
- `final_requested_qps` — what the driver asked for. Should be within a few
  percent of `final_achieved_qps` on a converged run.

`score` is `final_achieved_qps` divided by the QPS number achieved on an
older reference system to reflect the platform's relative speedup.

`is_fixed_qps` is `0` for the default search mode. It is `1` when you pass
`-q` (see [Fixed-QPS experiments](#fixed-qps-experiments) below), and the
`overall` block then reports observed p95 at the fixed load rather than a
saturation point.

Per-instance CSVs live at
`benchmark_metrics_<run_id>/feedsim_results_<1>.txt`; instance logs at
`benchmark_metrics_<run_id>/feedsim-multi-inst-<1>.log`; the runtime
breakdown at `benchmark_metrics_<run_id>/breakdown.csv`.

## FeedSim Mini

`feedsim_dlrm_mini` is the Mini version of `feedsim_dlrm`. After a short warmup,
it drives a fixed load for 10 seconds and reports the QPS the server sustains.

### Run with benchpress

Install the benchmark first (see [Install](#install)), then run:

```bash
./benchpress_cli.py run feedsim_dlrm_mini
```

### Run with run-feedsim-multi.sh

Run the script directly for short runs on an emulator, as root:

```bash
cd <path_to_DCPerf>
./benchmarks/feedsim/run-feedsim-multi.sh -n 1 -q 100 -d 10 -w 10 -r -1 \
  -x -1 -D 1 -R 42 -C 42 -N --depth=2 | tee mini.log
```

The output includes a JSON object. The score is `final_achieved_qps` in its
`overall` section divided by 57. For example, 88.18 QPS gives 1.547.

### Bound the thread pools and memory footprint

The retired `thrift_threads` / `run.sh -t` / Leaf `--threads` controls
are replaced by `io_threads` and `cpu_executor_threads`. Both default to
0 (available CPUs). DLRM allocates exactly one state per configured global
CPU executor thread, independently of the inbound I/O thread count.

For a smaller Mini footprint, bound both pools, for example:

```bash
./benchpress run feedsim_dlrm_mini -i '{"io_threads":8,"cpu_executor_threads":8}'
```

The old memory measurements do not apply to the revised pool sizing. A CPU
cpuset also bounds the automatic defaults. `run.sh` accepts `--io-threads`
and `--cpu-executor-threads`; Leaf accepts their underscore spellings.

## Advanced usage

### Fixed-QPS experiments

Instead of searching for the SLA-bound QPS, drive a fixed QPS and observe
latency:

```
./benchpress_cli.py run feedsim_dlrm -i '{"extra_args": "-q <QPS>"}'
```

`-q` accepts either a single value or a comma-separated list of QPS values;
in the latter case, FeedSim runs one experiment per value in sequence.
`-d <seconds>` sets the per-experiment duration (default 300 s). Warmup
adds ~120 s to each experiment, and object-graph population adds ~1–2 min
on top; a single fixed-QPS point takes ~7 min end-to-end.

Example — sweep low-load points to inspect the p95 cliff at cold-channel:

```
./benchpress_cli.py run feedsim_dlrm -i '{"extra_args": "-q 5,20,50,100,150"}'
```

### Multi-instance sizing

The recommended `feedsim_dlrm` job and `feedsim_autoscale_dlrm` both use
`run-feedsim-multi.sh` without an instance-count override. The total instance
count is the sum of `ceil(node_physical_cores / 128)` across CPU-bearing NUMA
nodes. Rounding happens separately within each node:

| Available physical cores per CPU NUMA node | Total instances |
|---|---|
| One node with 128 cores | 1 |
| One node with 129 cores | 2 |
| Two nodes with 64 cores each | 2 |
| Two nodes with 124 cores each | 2 |
| One node with 129 cores and one with 64 cores | 3 |

Only cores in the runner's available CPU affinity count. SMT siblings stay in
the same instance and count as one physical core; memory-only nodes add no
instances. Each automatic instance receives at most 128 physical cores from
one CPU NUMA node, with its own server, driver and `mock_services` process.
Every instance is pinned to its assigned CPUs. When both the instance count and
CPU NUMA node count exceed one, the runner also uses `numactl` to bind memory to
the node(s) local to those CPUs. Single-instance and single-CPU-node runs use
`taskset` and inherit the caller's memory policy. If `numactl` is unavailable,
the runner falls back to `taskset` with a warning.

Pass `--no-bind-memory` to retain CPU pinning without restricting memory nodes:

```
./benchpress_cli.py run feedsim_dlrm -i '{"extra_args": "--no-bind-memory"}'
```

This preserves the inherited memory policy, including interleaving configured
by the caller across CPU and CXL memory-only nodes. It does not enable
interleaving itself. The option applies to both FeedSim and `mock_services`.

For an explicit total instance count, use `feedsim_dlrm_custom`:

```
./benchpress_cli.py run feedsim_dlrm_custom -i '{"num_instances": 2}'
```

When running `run-feedsim-multi.sh` directly, omit `-n` or use `-n 0` for
automatic sizing, use `-n -1` for exactly one instance per CPU NUMA node, or
use a positive `-n` to override the total count. Positive overrides can span
CPU NUMA nodes; when memory binding is enabled, it uses the nodes local to the
assigned CPUs.
The standard jobs also accept runner flags through `extra_args`, for example:

```
./benchpress_cli.py run feedsim_dlrm -i '{"extra_args": "-n -1"}'
```

Overall QPS is the sum across instances. `average_latency_msec` is the average
of their p95 latencies; inspect each instance's p95 when evaluating the SLA.

### Driver depth (fixing CPU/latency under-utilization)

The `depth` parameter sets the driver's pipeline depth — the maximum number of
outstanding (in-flight) requests per driver connection. The driver's total
offered concurrency is `driver_threads × connections × depth`, so with the
default `depth=1` the driver can cap the achievable load below what the server
can actually handle.

**Increase `depth` beyond 1 when the final benchmarking phase saturates neither
CPU nor latency** — i.e. the final achieved p95 latency is well below the SLA
limit (`sla_p95_ms`, default 700 ms) *and* the CPU utilization during the final
5-minute benchmarking phase is less than ~90%. In that situation the reported QPS
is limited by driver concurrency rather than by the server, so it understates the
hardware's true capacity. Raising `depth` (start with `2`) lets the driver offer
more concurrent load until the server becomes the bottleneck — either CPU-bound
(~100% utilization) or latency-bound (p95 ≈ SLA). **This is likely necessary on
high-performance ARM cores**, which can otherwise sit at 80–90% CPU with p95 far
below the SLA at `depth=1`.

```
# Force driver depth 2
./benchpress_cli.py run feedsim_dlrm -i '{"depth": 2}'
```

There is also an **adaptive depth** mechanism (on by default) that raises the
depth automatically during the peak-finding stage until the server saturates
(system CPU ≥ 95% or p95 ≥ SLA). It catches *severe* under-utilization early, but
because it evaluates saturation on the high-load peak/search probes rather than
on the final SLA-converged operating point, it **may not catch all
under-utilization cases**. If you still observe under-utilization in the final
result (low CPU + p95 well under SLA), increase `depth` manually as above. When
adaptive depth is on, a manually-set `depth` acts as the starting floor the
adaptive search raises from; to pin an exact fixed depth, also set the
`FEEDSIM_ADAPTIVE_DEPTH_MAX=0` environment variable to disable adaptive search.

### Customized runs — `feedsim_dlrm_custom`

`feedsim_dlrm` and `feedsim_autoscale_dlrm` expose driver depth, mock-connection
retry settings and `extra_args`; instance sizing is automatic. The rest of the
calibrated recipe is baked into the `run.sh` / `LeafNodeRank` defaults so that
standard runs are directly
comparable across platforms. For parameter sweeps and one-off experiments,
`feedsim_dlrm_custom` runs the same workload, defaults to one instance and
surfaces every calibrated parameter as an explicit var you can override with
`-i` — no need to edit `run.sh`:

```
./benchpress_cli.py run feedsim_dlrm_custom -i '{"dlrm_batch_size": "64", "server_zstd": "0"}'
```

The overridable vars and their (calibrated) defaults are listed in
[Other parameters](#other-parameters) below. Use `feedsim_dlrm` or
`feedsim_autoscale_dlrm` for the standard calibrated runs.

### Other parameters

This section lists the calibrated parameters of the DLRM workload. They are
carefully tuned to make the benchmark's performance characteristics closely
match the ranking & aggregation systems in production, so we **do not**
recommend you change them just for better performance — change them only for
research purposes.

These parameters are **baked into the `run.sh` / `LeafNodeRank` defaults**, so
`feedsim_dlrm` and `feedsim_autoscale_dlrm` no longer accept them via `-i`
(those jobs expose driver depth, mock-connection retry settings and `extra_args`).
To override any of them, use the [`feedsim_dlrm_custom`](#customized-runs--feedsim_dlrm_custom)
job, where each is exposed as a var:

| Var | Purpose | Default |
|---|---|---|
| `num_instances` | Total instance count for `feedsim_dlrm_custom`: positive for an explicit count, `0` for automatic sizing, `-1` for one per CPU NUMA node. The standard jobs use automatic sizing. | `1` |
| `sla_p95_ms` | SLA target in ms. The runner searches for the highest QPS keeping p95 ≤ this. | `700` |
| `depth` | Driver pipeline depth (max outstanding requests per connection; total in-flight = `driver_threads × connections × depth`). Raise (e.g. `2`) when the final phase saturates neither CPU nor latency — often needed on high-perf ARM. See [Driver depth](#driver-depth-fixing-cpulatency-under-utilization). | `1` |
| `async_io` | Async (non-blocking) I/O mode; eliminates thread starvation on high-core CPUs. Set `0` to disable. | `1` |
| `io_dist` | I/O latency distribution: `fixed`, `exponential`, or `lognormal`. | `fixed` |
| `io_mean` | Mean I/O latency in ms. | `200` |
| `dlrm_model` | Path to the TorchScript DLRM model (`.pt`). | `models/dlrm_small.pt` |
| `dlrm_batch_size` | Batch size for DLRM inference. | `32` |
| `dlrm_threads` | LibTorch intra-op thread count. | `1` |
| `dlrm_inferences` | DLRM inference calls per request. | `1` |
| `feature_extractors` | Enable the feature-extraction pipeline before ranking inference. Set `0` to disable. | `1` |
| `feature_complexity` | Complexity level (1–10) of the feature-extractor pipeline. Higher = more work per story. | `8` |
| `num_stories` | Stories per request (server-side feature extraction). | `400` |
| `extractors_per_story` | Feature extractors randomly selected per story. | `240` |
| `story_processors_per_story` | Story-processor pipeline passes per story (0 disables). Mirrors prod scoring + filter + blend + serdes + topK. | `2` |
| `stories_per_processor_pass` | MockStories per story-processor pass. | `150` |
| `stories_per_request` | Silesia snippet count per request. | `10` |
| `mock_tls` | Enable TLS on outbound `MockServicesClient` channels. | `1` |
| `mock_zstd_frac` | Fraction of `MockServicesClient` channels with ZSTD enabled. | `0.9` |
| `mock_keepalive_interval_ms` | Keepalive ping interval per channel (0 disables). Defeats the cold-channel p95 cliff at low QPS. | `200` |
| `rpc_fanout_scale` | Scale factor applied to per-session fanout counts. | `0.10` |
| `server_zstd` | Enable ZSTD compression on server-side response payloads. | `1` |
| `silesia_dir` | Silesia corpus directory (resolved under the feedsim root). | `silesia` |
| `extra_args` | Escape hatch — appended to the runner CLI verbatim. | `""` |

Note:
1. `io_dist` and `io_mean` will not actually be used in Feedsim V2, the actual
RPC latency distribution is controlled by `rpc_dist.json`.
2. Meaning of `rpc_fanout_scale`: when it's 1, each request will fan out over 2000
RPC requests to the mock_services (which is the average number of outbound RPC calls
the ranking server will do for each incoming request). That will be too heavy for this
benchmark, so we need to set this to a lower number.

Runner-level parameters (can be passed via `extra_args` parameter):

| Flag | Purpose | Default |
|---|---|---|
| `-q <QPS[,QPS...]>` | Run at fixed QPS instead of searching. | search mode |
| `-d <sec>` | Per-experiment duration. | `300` |
| `-p <port>` | `LeafNodeRank` listen port. | `11222` |
| `-N` | No-retry mode. Skip sleep and PID checking in load test startup. | off |
| `-D <sec>` | Drain time after each experiment. | `5` |
| `-R / -C` | Seeds for the LeafNodeRank / PointerChase RNGs. | time-based |
| `-o <file>` | Result output filename. | `feedsim_results.txt` |

For the full list of runner flags, see
`./benchmarks/feedsim/run.sh -h`.

## Tracing with DynamoRIO

FeedSim can record an instruction and memory trace of `LeafNodeRank` with the
[DynamoRIO](https://dynamorio.org/) `drmemtrace` client during the final
measurement window. DynamoRIO is linked into `LeafNodeRank` only when enabled
at install time; a default install is unchanged.

### Install

```bash
ENABLE_DR_TRACE=1 ./benchpress_cli.py install feedsim_dlrm -f
```

This builds DynamoRIO (`cronbuild-11.90.20482`) into
`benchmarks/feedsim/third_party/dynamorio` and links it statically into
`LeafNodeRank`. Pass `-f` to rebuild an existing install without tracing. The
same build serves both `feedsim_dlrm` and `feedsim_autoscale_dlrm`.

### Collect a trace

Multi-instance (`feedsim_autoscale_dlrm`, traces only the instance on port
`21212`; `FEEDSIM_ADAPTIVE_DEPTH_MAX=1` caps driver depth at 1 so tracing
stays within the 700 ms SLA):

```bash
FEEDSIM_ADAPTIVE_DEPTH_MAX=1 DCPERF_DR_TRACE=1 DR_TRACE_OUTDIR=/path/to/trace \
  ./benchpress_cli.py run feedsim_autoscale_dlrm
```

Single-instance (`feedsim_dlrm`):

```bash
DCPERF_DR_TRACE=1 DR_TRACE_OUTDIR=/path/to/trace ./benchpress_cli.py run feedsim_dlrm
```

The runner creates `DR_TRACE_OUTDIR` automatically. During the final
measurement window, `LeafNodeRank` waits on `$DR_TRACE_OUTDIR/dr_trace_trigger`;
after `DR_TRACE_SETTLE_SECONDS`, the runner triggers tracing across all
`LeafNodeRank` threads for `DR_TRACE_DURATION_SECONDS`, then waits for the
output directory to finish flushing after the benchmark exits. Raw per-thread
files are written under
`$DR_TRACE_OUTDIR/drmemtrace.LeafNodeRank.<pid>.<n>.dir/raw/`.

| Variable | Default | Meaning |
|---|---|---|
| `DCPERF_DR_TRACE` | unset | Set to `1` to trace during the final window. |
| `DR_TRACE_OUTDIR` | `/tmp/drmemtrace_out` | Directory for the trigger pipe and output trace. |
| `DR_TRACE_SETTLE_SECONDS` | `30` | Delay from the start of the final window before triggering. |
| `DR_TRACE_DURATION_SECONDS` | `10` | Trace duration in seconds. |
| `DR_TRACE_PORT` | unset | Instance port to trace. Defaults to the sole instance, or port `21212` in multi-instance runs. |
| `DR_TRACE_TRIGGER` | `pipe` | `pipe` (runner-triggered), `delay` (10 s trace starting 15 s after server start), or `off`. |
| `DR_TRACE_FLUSH_TIMEOUT_SECONDS` | `300` | Maximum wait in seconds for trace files to finish flushing. |

### Decode the trace

Run `drraw2trace` on the host that collected the trace so it can read the
binaries listed in `raw/modules.log`:

```bash
DR=./benchmarks/feedsim/third_party/dynamorio
D=/path/to/trace/drmemtrace.LeafNodeRank.<pid>.<n>.dir
mkdir -p "$D/trace"
"$DR/tools/bin64/drraw2trace" -indir "$D/raw" -out "$D/trace" -jobs "$(nproc)"
```

Optional checks with `drcachesim`:

```bash
"$DR/bin64/drrun" -t drcachesim -simulator_type invariant_checker -indir "$D"
"$DR/bin64/drrun" -t drcachesim -simulator_type basic_counts -indir "$D"
```

### Notes

- **Disk space:** A 10 s trace can require tens of GB for raw and decoded
  files combined; point `DR_TRACE_OUTDIR` to a filesystem with enough free
  space.
- **Performance impact:** Tracing degrades benchmark performance compared to a
  non-tracing run (it stalls `LeafNodeRank` during capture and flush). Do not
  use a traced run's score as a performance result; the benchmark JSON marks
  traced runs with `"dr_trace": 1`.
- **Unsupported jobs:** `feedsim_dlrm_mini` is not supported.

## Legacy — `feedsim_autoscale` (v1)

Again, due to the fundamental change in software architecture and threading model,
the legacy PageRank-based v1 job has become inaccurate and will not be supported here. If you would like to
run it, please check out the [main branch](https://github.com/facebookresearch/DCPerf/tree/main/packages/feedsim)
for Github users or the `v1` folder under the DCPerf root for internal users.

## Mock-service connection retries

MockServicesClient creates a fresh connection for each attempt and probes
`getStatus` before accepting it. TCP/TLS connection completion is awaited
before creating the Rocket channel, so a pending TLS handshake cannot expose
an invalid socket state to its read callback. The default is one initial attempt plus five
retries, with 100, 200, 400, 800 and 1,000 ms delays. Exceptions are rethrown
only after retries are exhausted; successful initialization starts keepalive.

| Benchpress parameter | run.sh option | Default |
| --- | --- | --- |
| `mock_connect_retries` | `--mock-connect-retries` | 5 |
| `mock_connect_initial_backoff_ms` | `--mock-connect-initial-backoff-ms` | 100 |
| `mock_connect_max_backoff_ms` | `--mock-connect-max-backoff-ms` | 1000 |
| `mock_connect_timeout_ms` | `--mock-connect-timeout-ms` | 30000 per attempt |

LeafNodeRank accepts the corresponding underscore options, such as
`--mock_connect_retries=0` to disable retries. Backoff intervals and probe
timeout must be positive, and maximum backoff must be at least the initial
backoff. The probe timeout bounds each attempt, not the entire retry sequence.

### Local connection capacity

A worker creates a client for every SREventBase. On large hosts this exceeds
one source IP's ephemeral-port capacity (for example, 216 workers ×176
SREventBases =38,016 connections versus 32,768 ports in 32768–65535). The multi-instance runner defaults
its mock-service host to `127.0.0.1` and uses multiple loopback source IPs:
`127.0.0.2,127.0.0.3,127.0.0.4,127.0.0.5`. It retains the full client pool.

`MOCK_SERVICES_HOST` overrides the host used by the Leaf and readiness probe.
`MOCK_CONNECT_BIND_IPS` sets comma-separated numeric source IPs, selected
round-robin once per logical client. Source and destination must use the same
IP family. Set it to an empty string for normal OS-selected binding. Direct
MockServicesClient callers use normal binding unless the variable is set.
The automatic four-IP default applies only to the runner's IPv4 loopback
host. Larger pools may require more IPs; port range, reserved ports and
TIME_WAIT reuse also affect available capacity.

### Connection failure policy

`--mock-connect-failure-policy` (`mock_connect_failure_policy` in Benchpress)
selects what a server worker does after connection retries are exhausted:

| Policy | Behavior |
| --- | --- |
| `fallback` (default) | Clear all clients for that worker, stop constructing clients, and use the legacy I/O sleep path. |
| `abort` | Print the connection error and terminate LeafNodeRank with a nonzero exit status. |
| `continue` | Warn, retain successful clients, and construct clients for the remaining EventBases. |

In `continue` mode, outbound RPCs use the successful clients that remain.
If every connection fails, the empty client list still selects legacy sleep.
Both `fallback` and `continue` can change benchmark work. Use `abort` when
benchmark validity requires all mock-service clients to connect:

```bash
./benchpress run feedsim_dlrm -i '{"mock_connect_failure_policy":"abort"}' -k perf
```

A worker logs its ready-client count after initialization. `run.sh` waits
for every worker report and the listening port before starting the driver,
so a late startup failure cannot begin a QPS search. The existing 120-second
Leaf startup deadline still applies. Startup policies do not add reconnection
after the worker begins serving requests.

### Mock-service readiness and regression tests

`run-feedsim-multi.sh` waits for a successful Rocket `getStatus` RPC using
`mock_services_probe` before starting each main FeedSim program. The probe
uses the same client and TLS settings as mock-service connections. It has a
100 ms per-attempt timeout, and failed probes are followed by a 100 ms wait.
The default readiness deadline is 30 seconds, configurable with
`FEEDSIM_MOCK_READY_TIMEOUT_SECS`. A dead service or expired deadline fails
the run; failed FeedSim instance processes also return nonzero to Benchpress.
Readiness diagnostics are written to `mock_services_N.log.readiness`.
Mock services use a 1 ms write-batching timer to bound response flushing
for isolated probes; the pinned Thrift/Folly end-of-loop flush can otherwise
wait for another socket event, including with TLS. Actual delay is subject
to the Thrift timer resolution (approximately 10 ms in the pinned build),
so this also bounds flushing during benchmark RPCs.

Run the network regression tests after installation, with the installed
build's library paths configured as for `run-feedsim-multi.sh`:

```bash
python3 packages/feedsim/test_mock_connections.py \
  --feedsim-root "$PWD/benchmarks/feedsim" -v
```

The tests exercise real plaintext/TLS Rocket endpoints, reject TCP-only and
wrong-TLS endpoints, verify source-IP binding and capped backoff, delayed-start recovery and delayed TLS handshakes, and
force one successful client followed by a refused connection to distinguish
all three failure policies. They also verify runner readiness and failure
propagation. Run tests before benchmarks because the runner tests use the
normal FeedSim ports.

## Request outcomes and measurement validity

Achieved QPS now counts successful completed requests, rather than requests sent.
Latency percentiles cover successful responses. Error responses carry an explicit
wire flag, so valid empty responses remain successes. Failed futures stop the
normal session continuation; they are not delivered as successful empty data.

Each measurement CSV records `sent_requests`, `successful_requests`,
`failed_requests`, `pending_requests`, `server_errors`, `transport_errors` and
`elapsed_secs`. Counts reconcile as sent = successful + failed + pending.
Pending requests at measurement shutdown are reported separately from failures.
Responses to requests sent before a stats reset are excluded from the new window.

The JSON report exposes success/failure QPS, counts and rates. Success/failure
rates use completed requests as their denominator; completion and pending rates
use sent requests. The final measurement is independently checked for request
failures and, during QPS search, the target SLA. Invalid runs retain their raw
measurements and receive a zero score; `benchmark_valid` and `validity_flags`
explain their status. Fixed-QPS experiments report achieved latency without an
implicit SLA requirement. Historical sent-request QPS is not identical to this
successful-completion metric.

### Request diagnostics

The benchmark JSON keeps the stock FeedSim metrics fields. QPS counts successful
completed requests. Detailed request counts, success/failure/pending rates, and
validity flags are recorded in `feedsim_debug_metrics.log`, with one JSON object
per measurement attempt. The `copymove` hook moves this log into the run's
`benchmark_metrics_*` folder. Failed request accounting or a final SLA miss
returns a nonzero status and a zero score; inspect the diagnostic log for details.
