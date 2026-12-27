<!--
Copyright (c) Meta Platforms, Inc. and affiliates.

This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
-->
# DCPerf

DCPerf is a benchmark suite designed to represent real-world hyperscale
cloud applications in
the datacenter. It is meant for hardware vendors, system software
developers and researchers to evaluate their new products and conduct
performance projection & modeling in a way that can better represent
real-world production workload developed by internet application companies
and run in hyperscale cloud datacenters.

## Overview

Hyper-scale and cloud datacenter deployments constitute the largest market share
of server deployments in the world today. Workloads developed by large-scale
internet companies running in their datacenters have very different
characteristics than those in high performance computing (HPC) or traditional
enterprise market segments. Therefore, server deployment considerations,
trade-offs and objectives for data center use cases are also significantly
different from other market segments and require a different set of benchmarks
and evaluation methodology. Existing benchmarks (e.g. SPEC and Geekbench)
fall short of capturing these characteristics and hence do not provide a
reliable avenue to design and optimize modern server and datacenter designs.

To better evaluate the performance and efficiency of hardware for datacenter
deployments, we developed DCPerf, a collection of benchmarks to represent the
largest categories of workloads that run in cloud deployments. Each benchmark
within DCPerf is designed by referencing a major application
running in the cloud and then using numerous open-source frameworks and
libraries with proper composition tuning to match the characteristics of that
reference application. The motivation is that if we design and optimize the
hardware and software on future server platforms for these benchmarks,
it would help improve performance and efficiency of real-world cloud workloads.

For more information, see:

- [**Workload Coverage**](#workload-coverage)
  - [AI/ML Benchmarks](#aiml-benchmarks)
  - [WDLBench](#wdlbench)
  - [System Bench](#system-bench)
  - [Memory Benchmarks](#memory-benchmarks)
- [**Representativeness**](#representativeness)
- [**Versioning**](#versioning)
- [**Getting Started**](#getting-started)
  - [System Requirements](#system-requirements)
  - [Install Prerequisites](#install-prerequisites)
    - [On CentOS Stream 9/10](#on-centos-stream-910)
    - [On Ubuntu 22.04/24.04](#on-ubuntu-22042404)
  - [Using Benchpress](#using-benchpress)
  - [Sanity Check on the System](#sanity-check-on-the-system)
    - [System Check command](#system-check-command)
    - [Health check](#health-check)
  - [Install and Run Benchmarks](#install-and-run-benchmarks)
    - [Installation](#installation)
    - [Uninstall](#uninstall)
    - [Execution](#execution)
    - [Getting results](#getting-results)
  - [Getting DCPerf Score](#getting-dcperf-score)
  - [DCPerf Mini](#dcperf-mini)
  - [Monitoring system performance metrics](#monitoring-system-performance-metrics)
  - [PerfPub](#perfpub)
  - [Profiling](#profiling)
  - [Tracing](#tracing)
  - [Expected CPU Utilization](#expected-cpu-utilization)
- [**Limitations and Future Works**](#limitations-and-future-works)
- [**LICENSE**](#license)
- [**Related Publication**](#related-publication)

## Workload Coverage

DCPerf v2 consists of multiple benchmarks and provides coverage for the
major production workloads listed as follows:

<table>
  <tr>
   <td>Benchmarks </td>
   <td>Programming Languages</td>
   <td>Libraries / SW Stack</td>
   <td>Application domain they represent</td>
  </tr>
  <tr>
   <td><a href="packages/mediawiki/README.md">Mediawiki</a></td>
   <td>PHP, Hack</td>
   <td>HHVM-3.30, Mediawiki, Memcached, MySQL, Nginx, Siege</td>
   <td>Web Serving (Facebook) </td>
  </tr>
  <tr>
   <td><a href="packages/feedsim/README.md">FeedSim</a></td>
   <td>C++</td>
   <td>Oldisim Library, ZLIB, Boost, OpenSSL, BZIP2, LZ4, Snappy,
       libevent, jemalloc, lzma, libsodium, rsocket, fmt, FBThrift,
       Folly, wangle, fizz
  </td>
   <td>Object Aggregation, Ranking/Inference </td>
  </tr>
  <tr>
   <td><a href="packages/ucache_bench/README.md">UCacheBench</a></td>
   <td>C++, Python</td>
   <td>CacheLib, mcrouter, Folly, FBThrift</td>
   <td>Data Caching, Look-aside Cache</td>
  </tr>
  <tr>
   <td><a href="packages/spark_standalone/README.md">SparkBench</a></td>
   <td>Java, SQL</td>
   <td>Apache Spark, OpenJDK</td>
   <td>Data Analytics, Query Engine </td>
  </tr>
  <tr>
   <td><a href="packages/django_workload/README.md">DjangoBench</a> </td>
   <td>Python, C++ </td>
   <td>Django framework, UWSGI, Apache Cassandra, Memcached, Siege</td>
   <td>Web Serving (Instagram) </td>
  </tr>
  <tr>
   <td>
   <a href="packages/video_transcode_bench/README.md">VideoTranscodeBench</a>
   </td>
   <td>C++ </td>
   <td>ffmpeg, svt-av1, libaom, x264</td>
   <td>Video Processing </td>
  </tr>
  <tr>
   <td><a href="packages/halcyon/README.md">Halcyon</a> (experimental)</td>
   <td>C++, Python</td>
   <td>io_uring, Folly, FBThrift, RocksDB</td>
   <td>Local and paired distributed storage</td>
  </tr>
</table>

In DCPerf v2, UCacheBench succeeds [TaoBench](packages/tao_bench/README.md)
for benchmarking modern data caching services with a look-aside model and a
modern software stack. TaoBench v1/v2 will continue to exist and be supported
for measuring performance signals for kernel scheduling, system calls and NIC
throughput.

### AI/ML Benchmarks

DCPerf includes specialized benchmarks focusing on AI/ML workloads commonly found in datacenter deployments.
These benchmarks are in the `ai` suite; use `./benchpress_cli.py -b ai ...`
to access them, for example `./benchpress_cli.py -b ai list`.

<table>
  <tr>
   <td>Benchmarks </td>
   <td>Programming Languages</td>
   <td>Libraries / SW Stack</td>
   <td>Application domain they represent</td>
  </tr>
  <tr>
   <td><a href="packages/adsim/README.md">AdSim</a></td>
   <td>C++</td>
   <td>AdSim Framework, Folly, FBThrift, FBGEMM, Treadmill</td>
   <td>Server-client AI Inference workload Simulation, Model Inference</td>
  </tr>
  <tr>
   <td><a href="packages/ai_wdl/fbgemm/README.md">FBGEMM</a> (AI_WDL) </td>
   <td>C++, Python</td>
   <td>FBGEMM</td>
   <td>Table-based Embedding Inference, Recommendation Systems, key GEMM kernels</td>
  </tr>
  <tr>
   <td><a href="packages/ai_wdl/rebatch/README.md">Rebatch</a> (AI_WDL) </td>
   <td>C++</td>
   <td>Memcpy</td>
   <td>Tensor Rebatching, Model Inference Optimization</td>
  </tr>
  <tr>
   <td><a href="packages/ai_wdl/deser/README.md">Tensor Deserialization</a> (AI_WDL) </td>
   <td>C++</td>
   <td>folly, memcpy</td>
   <td>Tensor Deserialization, Prediction Request Tensor Deserialization</td>
  </tr>
  <tr>
   <td><a href="packages/ai_wdl/chm/README.md">Concurrent HashMap</a> (AI_WDL) </td>
   <td>C++</td>
   <td>Concurrent Data Structures, folly</td>
   <td>Concurrent HashMap Operations, Model Feature Lookup</td>
  </tr>
  <tr>
   <td><a href="packages/ai_wdl/type_conversion/README.md">Type Conversion</a> (AI_WDL) </td>
   <td>C++</td>
   <td>Google Benchmark, SIMD intrinsics</td>
   <td>Conversion between float32, float16, bfloat16 and int8 for AI/ML workloads</td>
  </tr>
  <tr>
   <td><a href="packages/ai_wdl/pytorch_gemm_dispatch/README.md">PyTorch GEMM Dispatch</a> (AI_WDL) </td>
   <td>C++, Python</td>
   <td>PyTorch, cuBLAS, CUDA Driver API</td>
   <td>Host-side standalone and workload-shaped PyTorch GEMM dispatch measurement without GPU kernel execution</td>
  </tr>
</table>

### WDLBench

Also, DCPerf includes micro-benchmarks focusing on hot and common functions/routines in the datacenter.
WDLBench is in the `wdl` suite; use `./benchpress_cli.py -b wdl ...`
to access it, for example `./benchpress_cli.py -b wdl list`.

**Note:** WDLBench has different usages than other benchmarks. To use it, please first go
through this README, and then go to WDLBench's
specific [README](packages/wdl_bench/README.md).

<table>
  <tr>
   <td>Benchmarks </td>
   <td>Programming Languages</td>
   <td>LIbraries / SW Stack</td>
   <td>Application domain they represent</td>
  </tr>
  <tr>
   <td>
    <a href="packages/wdl_bench/README.md">WDLBench</a>
   </td>
   <td>C++ </td>
   <td>folly, fbthrift, zstd, openssl</td>
   <td>Widely distributed functions across different workloads</td>
  </tr>
</table>

### System Bench
DCPerf's system bench focuses on system performance metrics (kernel scheduler and syscalls).
These micro-benchmarks are in the `system` suite; use
`./benchpress_cli.py -b system ...` to access them, for example
`./benchpress_cli.py -b system list`.

<table>
  <tr>
   <td>Benchmarks </td>
   <td>Programming Languages</td>
   <td>LIbraries / SW Stack</td>
   <td>Application domain they represent</td>
  </tr>
  <tr>
   <td>
    <a href="packages/schbench/README.md">Schbench</a>
   </td>
   <td>C</td>
   <td>Kernel Scheduler Benchmark</td>
   <td><a href="https://kernel.googlesource.com/pub/scm/linux/kernel/git/mason/schbench">Linux Kernel Schbench</a></td>
  </tr>
  <tr>
   <td>
    <a href="packages/syscall/README.md">Syscall</a>
   </td>
   <td>C++</td>
   <td>getpid, nanosleep, tcp-related</td>
   <td>Common system call benchmarks</td>
  </tr>
</table>

### Memory Benchmarks

These benchmarks are designed to be memory intensive and measure the performance
of tiered memory systems, such as systems with CXL memory. They are in the `mem`
suite, defined in `benchpress/config/benchmarks_mem.yml` and `jobs_mem.yml`.
Use `./benchpress_cli.py -b mem ...` to access them, for example
`./benchpress_cli.py -b mem list`.

<table>
  <tr>
   <td>Benchmarks </td>
   <td>Programming Languages</td>
   <td>Libraries / SW Stack</td>
   <td>Application domain they represent</td>
  </tr>
  <tr>
   <td>
    <a href="packages/silo/README.md">Silo</a>
   </td>
   <td>C++</td>
   <td>Masstree, jemalloc, libnuma, BerkeleyDB, OpenSSL, lz4</td>
   <td>In-memory OLTP database; runs TPC-C, YCSB (A/B/C/E/F), and a KV microbenchmark. From <a href="https://github.com/stephentu/silo">stephentu/silo</a> (Tu et al., SOSP 2013).</td>
  </tr>
  <tr>
   <td>
    <a href="packages/graph500/README.md">Graph500</a>
   </td>
   <td>C</td>
   <td>OpenMPI</td>
   <td>Data-intensive supercomputing benchmark; v3 reference BFS over a synthetic Kronecker graph, reported in TEPS. From <a href="https://github.com/graph500/graph500">graph500/graph500</a> (tag 3.0.1). Graph SCALE is user-configurable via <code>-i '{"scale":"&lt;N&gt;"}'</code>.</td>
  </tr>
  <tr>
   <td><a href="packages/gapbs/README.md">GAPBS</a> (multi-instance)</td>
   <td>C++</td>
   <td>GAP Benchmark Suite, OpenMP, systemd cgroups</td>
   <td>Graph Analytics, Large / Tiered Memory (CXL) </td>
  </tr>
</table>

## Representativeness

When designing DCPerf, our goal is to have it represent real-world production
workloads. In other words, micro-architecture
and system optimizations that show improvement in DCPerf benchmark scores can
potentially help improve performance of production workloads. We establish such representativeness in three levels:

* **Gen-over-gen Performance Improvement**: The extent of performance improvement
on a newer, more powerful compute platform seen in DCPerf benchmarks is close
to the improvement that will show in the production application.
* **Hot Function Composition**: DCPerf benchmarks have the similar types of top
hot functions as their corresponding production applications, and the ratio among
the hot functions will also roughly match.
* **Micro-architecture Metrics and Top-down Analysis**: DCPerf can represent
the most important micro-architecture and top-down metrics that the production
applications show bottleneck and need optimization.

## Versioning

To start, we recommend you use the latest commit in the main branch and
regularly pull new commits to enjoy the feature improvements and bug fixes.
When making formal releases, DCPerf adopts [semantics versioning](https://semver.org/):

* Version number is represented as X.Y.Z, where X denotes MAJOR version, Y denotes
  MINOR version and Z denotes PATCH version
* The initial release will have the version number of 0.1.0
* Increment PATCH version when we make bug fixes or small enhancements to
  existing features (e.g. additional benchmark options, improvements to
  Benchpress framework or Perf hook)
* Increment MINOR version when we make larger new changes but does not break backward
  compatibility, for example but not limited to:
  - Scalability improvements in benchmarks that improve scores & utilization on newer
  CPUs but do not change scores on older ones;
  - Introducing new features in Benchpress framework
  - Introducing new metrics / new CPU support in the [Perf hook](#monitoring-system-performance-metrics)
  - Releasing new benchmarks to DCPerf
* Increment MAJOR version when we make substantial changes to the suite which
  will make scores obtained from this version incomparable to the older versions.

## Getting Started

This section will guide you through how to setup DCPerf, run benchmarks, collect scores,
monitor performance and identify whether a benchmark run is good.

### System Requirements

- CPU Architecture: x86_64 or aarch64
- OS: CentOS Stream 9/10, Ubuntu 22.04/24.04
- Running as the root user
- Have access to the internet
- Please set the open file limit (`ulimit -n`) to at least 1000000. For permanent change please
  edit `/etc/security/limits.conf`

### Install Prerequisites

We recommend using [scripts/install-deps.sh](scripts/install-deps.sh) to install
prerequisites for your operating system:

```bash
bash scripts/install-deps.sh
```

You can also install the prerequisites manually using the instructions below.
CentOS Stream 8 is EOL and is no longer supported.

#### On CentOS Stream 9/10

Install git, Python packages and system tools using DNF, then install the
remaining Python dependencies with pip:

```bash
dnf install -y git python3-pyyaml python3-pip xz-devel wget numactl sysstat
python3 -m pip install click tabulate pandas packaging
```

Enable EPEL and CRB repositories:

```bash
dnf install -y epel-release 'dnf-command(config-manager)'
dnf config-manager --set-enabled crb
```

#### On Ubuntu 22.04/24.04

Install git, the Python dependencies and system tools using APT:

```bash
sudo apt update
sudo apt install -y git python3-pip python3-click python3-yaml python3-tabulate python3-pandas python3-packaging numactl sysstat
```

### Using Benchpress

DCPerf uses Benchpress as the driver and framework to install, execute benchmarks,
report results, collect system information and monitor performance telemetries.

After installing the aforementioned prerequisite packages, Benchpress CLI should
work. You can test by trying the following command:

```bash
./benchpress_cli.py list
```

This command should list all currently available benchmark jobs in DCPerf, for example:

```
Job                              Tags                  Description
oss_performance_mediawiki        app,web,cpu           Default run for oss_performance_mediawiki
oss_performance_mediawiki_mlp    app,web,cpu           Tuned +MLP run for oss_performance_mediawiki
oss_performance_mediawiki_mem    app,web,cpu           Tuned +(MLP+LambdaChase) run for oss_performance_mediawiki
django_workload_default          app,django,cpu        Default run for django-workload
django_workload_arm              app,django,cpu        django-workload workload for ARM
django_workload_custom           app,django,cpu        Django-workload benchmark with custom parameters
......
```

You can also view the detailed information of a particular benchmark job using the
`info` command followed by the job name. For example:

```bash
root@hostname:DCPerf/ $ ./benchpress_cli.py info django_workload_default
Properties    Values
--- Job ---   django_workload_default
Description   Default run for django-workload
Roles         'clientserver, db'
Arguments     {'clientserver': {'args': ['-r clientserver',
                                         '-d {duration}',
                                         '-i {iterations}',
                                         '-p {reps}',
                                         '-l ./siege.log',
                                         '-s urls.txt',
                                         '-c {db_addr}'],
                                'vars': ['db_addr', 'duration=5M', 'iterations=7', 'reps=0']},
               'db': {'args': ['-r db']}}
Hooks         [{'hook': 'copymove',
                'options': {'after': ['benchmarks/django_workload/django-workload/client/perf.data'],
                            'is_move': True}}]
```

This allows you to learn what roles does the benchmark job have and what parameters the
benchmark job accepts.

### Sanity Check on the System

Before executing benchmarks, we recommend running `system_check` sub-command and the
health-check benchmark to see if your system meets the [requirements](#system-requirements).

#### System Check command

Benchpress provides a `system_check` sub-command to check a number of system configuration
that are most relevant to performance outcomes of DCPerf benchmarks. To perform the system
check, simply run the following:

```
./benchpress_cli.py system_check
```

System check will look for these system software and hardware configurations:

- System firmware
  - BIOS version and release date
  - NIC vendor, model and firmware version
  - BMC firmware (if exists)
- Kernel configurations
  - Kernel version
  - SELinux status (should be disabled)
  - Existence of `nvme-tcp` kernel module
  - Open file limit
  - Transparent Hugepage (THP) status
- Hardware configurations
  - Number of NUMA nodes
  - CPU Turbo Boost status (x86 only)
  - CPU Determinism (AMD only)
  - Memory speed
  - CPU base frequency
  - Hyperthreading / SMT status

An example output of the `system_check` subcommand can be as follows:

```
[root@hostname ~/benchpress]# ./benchpress_cli.py system_check
**** System Software ****
BIOS Version       F0EG3A06.sign
BIOS Release Date  05/23/2023
NIC Vendor         Broadcom Inc. and subsidiaries
NIC Product        BCM57504 NetXtreme-E 10Gb/25Gb/40Gb/50Gb/100Gb/200Gb Ethernet
NIC Firmware       223.0.164.0
BMC Firmware       23.13
**** Kernel Configurations ****
Kernel Version    6.8.0-51-generic
SELinux Status    Disabled          [OK]
NVME-TCP Module   Present           [OK]
Open Files Limit  1000000            [OK]
THP Status        madvise
**** Hardware Configurations ****
NUMA Nodes      1
CXL             Not Present
Boost Status    Enabled      [OK]
Determinism     "Power"
Memory Speed    4800 MT/s
Base Frequency  1200 MHz
SMT             Enabled
```

#### Health check

Health Check is a preliminary benchmark that runs a number of basic performance tests,
such as memory performance, network latency & bandwidth and system call throughput.
It's a good idea to run Health Check as a sanity test before spending more time to
run other time-consuming benchmarks to get an idea of whether the system is good.

To run Health Check, please see the instructions in its [README](packages/health_check/README.md).

### Install and Run Benchmarks

Each DCPerf benchmark has its own instruction for configuration and execution.
Please go to the [Workload Coverage](#workload-coverage) section and click on the links
to the benchmarks to view the detailed instructions on setting up and
running them. What's discussed in this section is an overview of Benchpress's
`install` and `run` commands.

For the short DCPerf Mini versions of these benchmarks, see
[DCPerf Mini](#dcperf-mini).

#### Installation

Before running a benchmark you need to install it. To install a benchmark in DCPerf,
you can simply run `./benchpress_cli.py install <job_name>` command. The installation
process will download and install the required third-party dependencies and build the
benchmark. For example:

```bash
./benchpress_cli.py install tao_bench_autoscale
```

If you have installed a benchmark before but would like to re-install, please add
`-f` flag:

```
./benchpress_cli.py install -f tao_bench_autoscale
```

Note that you will need to re-install the benchmark to make updates to the benchmarks
apply when you pull a newer version of DCPerf from Github. For cleaner re-install,
it's recommended to uninstall first using the `clean` command

#### Uninstall

To uninstall a benchmark, you can run the `clean` command. For example:
```bash
./benchpress_cli.py clean tao_bench_autoscale
```
Basically what it does is to remove the artifacts under `benchmarks/<bm_name>`,
which usually includes the executable of the benchmarks and some locally built
third party libraries. It will not remove dependencies installed manually (such
as HHVM) and installed to the system through `dnf` or `apt`.

#### Execution

To run a benchmark, you can use Benchpress's `run` command. For example:

```bash
./benchpress_cli.py run <benchmark_job_name> [-r role] [-i input_args]
```

There are two optional arguments, whether they are needed depend on the particular
benchmark you want to run, so please refer to the detailed instructions linked above.
  * `-r role`: The role in the benchmark to run. For example, `server`, `client`.
  * `-i input_args`: The user input parameters for the benchmark job. `input_args` should
  be a quoted JSON string (e.g. `-i '{"key1": "value1", "key2": "value2"}'`)

#### Getting results

After the benchmark is successfully run, it will print out a JSON object containing
some basic information of the systems, benchmark specifications and benchmark results.
You may check out one of the detailed benchmark instructions linked above to see the
sample output.

Besides, Benchpress will create a folder called `benchmark_metrics_<run_id>` for the
benchmark results. `<run_id>` is the UUID that will be printed out when the benchmark
successfully finishes. Inside the folder there will be at least two files:
  * `<benchmark_job_name>_metrics_<timestamp>_iter_None.json`: This will contain the same
  JSON data that Benchpress outputs when benchmark finishes;
  * `<benchmark_job_name>_system_specs_<timestamp>.json`: This will record detailed
  system configurations of the machine, such as:
    - CPU topology
    - DMI
    - Hardware
    - Kernel
    - OS Distro
    - Installed packages

### Getting DCPerf Score

After running five DCPerf benchmarks (TaoBench, FeedSim, DjangoBench, Mediawiki, SparkBench),
 you can obtain an overall DCPerf score of your
test machine by running `./benchpress_cli.py report score` command. We are currently in the
process of validating correlation of the Video Transcode benchmark so it's not yet included in
DCPerf overall score calculation. For example:

```bash
[root@hostname ~/DCPerf]# ./benchpress_cli.py report score
mediawiki: 4.741, single data point
django: 4.871, single data point
feedsim: 5.842, single data point
sparkbench: 3.361, single data point
taobench: 4.041, single data point
DCPerf overall score: 4.494
```

Note that by default the score reporter uses the latest results of the five benchmarks.
You can add the `--all` flag to have the reporter use all benchmark results available
in the DCPerf folder:

```bash
[root@hostname ~/DCPerf]# ./benchpress_cli.py report score --all
mediawiki: 5.211, median of 16 data points, stdev 4.83%, mean 5.067
django: 5.548, median of 4 data points, stdev 0.24%, mean 5.552
feedsim: 6.596, median of 4 data points, stdev 0.41%, mean 6.585
sparkbench: 3.620, median of 4 data points, stdev 0.51%, mean 3.622
taobench: 4.176, median of 4 data points, stdev 1.40%, mean 4.203
DCPerf overall score: 4.920
```

When there are multiple datapoints for a benchmark, the reporter will report median as the
score, followed by how many data points detected, run-to-run variation and the mean/average.
If there are only two datapoints, the reporter will report the average of the two.

When not all the five DCPerf benchmarks have been run, the reporter will also give a
geometric mean score based off what's available there, but it will be marked as "partial",
meaning it could not be treated as a complete overall score:

```bash
[root@hostname ~/DCPerf]# ./benchpress_cli.py report score --all
feedsim: 6.596, median of 4 data points, stdev 0.41%, mean 6.585
sparkbench: 3.620, median of 4 data points, stdev 0.51%, mean 3.622
taobench: 4.176, median of 4 data points, stdev 1.40%, mean 4.203
DCPerf partial geomean: 4.637
```

The score is defined as follows:

1. Each benchmark has a baseline performance metric, which is basically the
result we obtained from running DCPerf on a reference machine.
2. The "score" of a benchmark is defined as the ratio of the performance metric
achieved by the test machine to the baseline.
3. The DCPerf overall score is the geometric mean of all five benchmarks' scores.

### DCPerf Mini

DCPerf Mini is a set of short versions of the DCPerf benchmarks, for
environments where the full benchmarks take too long or need too much memory,
such as emulators and simulators. TaoBench, FeedSim, DjangoBench, MediaWiki,
SparkBench and VideoTranscodeBench each have a Mini job, a short version of a
full job. On 16 cores, most Mini jobs run in under a minute; DjangoBench takes
about 2 minutes and MediaWiki about 3. You can run them with benchpress, or run
their scripts directly to save more time and memory. Each Mini job reports its
own score with the same baseline as its benchmark;
`./benchpress_cli.py report score` does not include Mini jobs.

See [README_mini.md](README_mini.md) for the Mini jobs, how to run them, how to
read their scores and how to lower their memory use.

### Monitoring system performance metrics

Benchpress provides a hook called `perf` that can help you monitor system performance
metrics such as CPU utilization, memory usage, CPU frequency, network bandwidth and
some micro-architecture telemetries while running DCPerf benchmarks.

Regarding how to use this hook and what functionalities it can provide, please refer
to this [README](benchpress/plugins/hooks/perf_monitors/README.md).

To accurately collect micro-architectural telemetries, we highly recommend you stop
any other services and tools that will read the PMU or use the `perf` tool. This is
also _necessary_ if you use Intel PerfSpect 3.x as the backend tool to collect topdown
metrics on Intel platforms.

### PerfPub

[PerfPub](perfpub/README.md) summarizes benchmark results and relevant system
performance metrics collected with the `perf` hook, including CPU utilization,
memory usage, network traffic, CPU frequency and micro-architecture metrics.
It writes a CSV summary for comparing runs. When `breakdown.csv` is available
in the benchmark metrics artifact folder, PerfPub can automatically select the
benchmark execution window.

See the [PerfPub README](perfpub/README.md) for usage and metric filtering options.

### Profiling

DCPerf supports recording function profiles using `perf record` during the steady
state of the benchmark executions. To enable profiling, simply set the environment
variable `DCPERF_PERF_RECORD=1`. For example:

```
DCPERF_PERF_RECORD=1 ./benchpress_cli.py run oss_performance_mediawiki_mlp
```

After the benchmark finishes, the profile `perf.data` will be available in the
`benchmark_metrics_<uuid>` folder. (`benchmark_metrics_<uuid>/work` for SparkBench)

### Tracing

FeedSim can record an instruction and memory trace of its server with DynamoRIO
during the final measurement window. Install with `ENABLE_DR_TRACE=1` and run
with `DCPERF_DR_TRACE=1`; see
[Tracing with DynamoRIO](packages/feedsim/README.md#tracing-with-dynamorio).
To add tracing to another benchmark, see the
[`dr_trace` library](packages/common/dr_trace/README.md).

### Expected CPU Utilization

Below is a table of our expectation on CPU utilization of these benchmarks.
They can be used as a reference to see if a benchmark has run successfully and
sufficiently stressed the system. CPU utilization can be lower on platforms
with higher CPU core counts.

When available, `breakdown.csv` in the `benchmark_metrics_<run_id>` artifact
folder records precise timestamps for the benchmarking phase to evaluate.
Use [PerfPub](perfpub/README.md) to summarize benchmark results and relevant
performance metrics for that phase.

<table>
  <tr>
   <td>Benchmark </td>
   <td>Criteria </td>
   <td>CPU Utilization Target </td>
  </tr>
  <tr>
   <td>TaoBench </td>
   <td>Last 5~10 minutes (determined by `test_time` parameter) </td>
   <td>70~80% overall, 15~20% user </td>
  </tr>
  <tr>
   <td>UCacheBench </td>
   <td>Last 240 seconds </td>
   <td>60–65% for the production preset; &gt;80% for the extreme preset </td>
  </tr>
  <tr>
   <td>FeedSim </td>
   <td>Last 5 minutes </td>
   <td>80–100% </td>
  </tr>
  <tr>
   <td>DjangoBench </td>
   <td>Entire benchmark </td>
   <td>80–100% </td>
  </tr>
  <tr>
   <td>Mediawiki </td>
   <td>Last 10 minutes </td>
   <td>80–100% </td>
  </tr>
  <tr>
   <td>SparkBench </td>
   <td>Entire benchmark </td>
   <td>55~75% </td>
  </tr>
  <tr>
   <td>SparkBench </td>
   <td>Stage 2.0 full batch period </td>
   <td>90~100% </td>
  </tr>
  <tr>
   <td>VideoTranscodeBench </td>
   <td>Encoding periods (most of the execution time) </td>
   <td>85~100% </td>
  </tr>
</table>

## Limitations and Future Works

1. **Memory Representativeness.** DCPerf benchmarks generally exert less memory bandwidth and capacity
  pressure on the test machines than the actual production workloads on servers. We will continue to
  work on evaluating and improving memory representativeness in these benchmarks.

2. **Software Optimization Reflection.** When benchmarks in DCPerf were designed and
  implemented, they were referenced and evaluated based on earlier versions of production applications.
  Therefore, they may not reflect software optimizations that occurred later on for some more modern
  ISAs. We will actively update these benchmarks to catch up with the constantly evolving production
  applications.

## LICENSE

This source code is licensed under the MIT license found in the LICENSE file in the root directory of this source tree.

## Related Publication

Please cite the following paper if you use DCPerf in your work:

```bibtex
@inproceedings {su-dcperf,
author = {Su, Wei and Dhanotia, Abhishek and Torres, Carlos and Gandhi, Jayneel and Gholkar, Neha and Kanaujia, Shobhit and Naumov, Maxim and Subramanian, Kalyan and Andrei, Valentin and Yuan, Yifan and Tang, Chunqiang},
title = {DCPerf: An open-source, battle-tested performance benchmark suite for datacenter workloads},
booktitle = {Proceedings of the 48th IEEE/ACM International Symposium on Computer Architecture (ISCA'25)},
year = {2025},
}
```
