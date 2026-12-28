<!--
Copyright (c) Meta Platforms, Inc. and affiliates.

This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
-->
# TaoBench

## Setup

Ideally TaoBench needs three machines: one as the server and two as clients.
The server machine is the one that will be stressed and measured performance,
and the clients can be less powerful machines or machines of different hardware
configuration from the server.

To avoid bottleneck in network I/O, it is highly recommended to place the server
and client machines in the same network. We recommend the ping latency between
the machines to be in the range of 0.1ms and 0.15ms and the network bandwidth to
be at least 10Gbps for small to medium core count CPUs (<= 72 logical cores) or
20Gbps for high core count ones (>72 logical cores). The maximum NIC bandwidth we
recommend is 50Gbps.
If the client nodes are not available, we offer an option to run the server and
the clients on the same machine.

## Operating System

Currently TaoBench server can be run on CentOS Stream 8 or 9. However, we recommend
CentOS Stream 8 with Linux kernel 5.19 for best performance. Besides,
If IOMMU is enabled
in your system, please make sure you have IOMMU passthrough set in the
kernel boot cmdline (`iommu=pt` for x86_64 and `iommu.passthrough=1` for ARM),
otherwise the system will be soft locked up in network I/O when running
TaoBench and end up getting very low performance.

# Installation

Run the following commands under the DCPerf OSS repo (assuming you are logged in
as root and you have internet access):

```bash
./benchpress_cli.py install tao_bench_autoscale
```

This should automatically build and install all dependencies as well as TaoBench
server and client binaries.

## OpenSSL dependency

When installing TaoBench, the installer script will download and build OpenSSL
3.3.2 and link TaoBench server and client binaries to it. If you wish to use a
different version, you can prefix the installation command with `OPENSSL_BRANCH`
variable. The value of the variable should be a valid tag name in
[OpenSSL's Github repo](https://github.com/openssl/openssl/tags).
For example, to use OpenSSL 1.1.1w, run the following:

```bash
OPENSSL_BRANCH=OpenSSL_1_1_1w ./benchpress_cli.py install tao_bench_autoscale
```

**NOTE**: TaoBench requires gflags-devel-2.2.2. If you happen to have installed
an older version of gflags to support other software or benchmarks (e.g. Mediawiki)
after installing TaoBench, please reinstall gflags-devel-2.2.2 by running
`dnf install -y gflags-devel-2.2.2` before running TaoBench.

# Running TaoBench

## Recommended server job: `tao_bench_autoscale`

### Overview

`tao_bench_autoscale` can automatically scale TaoBench server based on your system's
CPU core count. The number of TaoBench server instances to spawn equals to the number
of CPU logical cores divided by 72, rounded up. This job will also distribute CPU cores and
memory evenly among all the TaoBench servers.

### Parameters

This job provides the following optional parameters that you may be interested in:

  - `num_servers`: Number of TaoBench servers to spawn. By default, this benchmark will
  spawn `ceil(NPROC / 72)` TaoBench server instances; you can override the default automatic
  scaling by specifying this parameter.
  - `memsize`: Total amount of memory to use by the benchmark, in GB. The default value
  is the total amount of available system memory (`MemTotal` in `/proc/meminfo`), but you
  can override it by specify this parameter if you don't want this benchmark to use all
  system memory.
  - `interface_name`: The name of the NIC that connects with the clients. Optional,
    default is `eth0`. You will need to specify this parameter if the name of your NIC
    is not `eth0`.
  - `warmup_time`: Time to warm up TaoBench server to let it reach a steady state, in seconds.
    The default is `10 * memsize` or 1200, whichever is greater. When auto-warmup
    detection is enabled (the default for this job), this is the maximum warmup
    duration rather than a fixed duration.
  - `test_time`: Time to stress TaoBench server and measure performance, in seconds.
    Optional, default is 720.
  - `bind_cpu`: When running on machines with multiple NUMA nodes, setting this to 1 will
    bind each server instance to the CPU node(s) that the assigned CPU cores belong to.
    This can minimize cross-socket traffic. By default this is set to 1, and you can set
    it to 0 to disable.
  - `bind_mem`: When running on machines with multiple NUMA nodes, setting this to 1 will
    bind each server instance to the memory node that is local to the CPU cores assigned
    to run the server instance. This can also minimize cross-socket traffic. The job
    configs default this to 0: on systems where total memory includes CPU-less CXL
    memory, the cache is sized from the system total while a bound instance can only
    use its local node, which can exhaust that node. With the default of 0, instances
    are not bound to a memory node and can use all memory. Set this to 1 to bind each
    instance to its local memory node (the previous default).
  - `sanity`: Sanity check to measure the network bandwidth and latency between the server
    and the client. The default is 0 which is not running the sanity check.
    Please set this to 1 if you would like to run the sanity check and measure
    network bandwidth and latency.
  - `port_number_start`: The starting port number for TaoBench server to listen to. Optional,
    default is 11211.

The following parameters are used for generating client side instructions and will not
have substantial effects on the server:
  - `server_hostname`: Hostname or IP address of the server machine to which the client
  machines can connect. The default value is the return value of the python function
  `socket.gethostname()` or the output of `hostname` command. If the current hostname of
  your server machine is not resolvable by other machines (e.g. `localhost`), please set
  this parameter to another resolvable hostname or an IP address that others can use
  connect to the server.
  - `num_clients`: The number of client machines. Default is 2, but you can change this
  if you plan to use a different number of client machines.

### Usage

You can simply run this job without setting any parameters if the following conditions
are met:
  1. You are satisfied with TaoBench's automatic scaling (If not, please set `num_servers`)
  2. You intend to use all available system memory (If not, please set `memsize`)
  3. The NIC on the server machine is called `eth0` in `ifconfig` (If not, please set `interface_name`)
  4. You are using 2 client machines (If not, please set `num_clients`)
  5. The hostname of the server machine is resolvable by others (If not, please set `server_hostname`)

Example usage on a 380-core machine with 384GB of memory:
```
[root@<server-hostname> ~/external]# ./benchpress_cli.py run tao_bench_autoscale
Will run 1 job(s)
Running "tao_bench_autoscale": Spawns multiple Tao benchmark servers depending on the CPU core count. After executing this job, please see the tail of benchpress.log for instructions
on starting clients. MAKE SURE to start clients within 1 minute.
Job execution command: ['./packages/tao_bench/run_autoscale.py', '--num-servers=0', '--memsize=384', '--interface-name=eth0', '--port-number-start=11211', '--test-time=720', '--real']Please run the following commands **simultaneously** on all the client machines.
Client 1:
./benchpress_cli.py run tao_bench_custom -r client -i '{"server_hostname": "<server-hostname>", "server_memsize": 64, "warmup_time": 3840, "test_time": 720, "server_port_number": 11211}'
./benchpress_cli.py run tao_bench_custom -r client -i '{"server_hostname": "<server-hostname>", "server_memsize": 64, "warmup_time": 3840, "test_time": 720, "server_port_number": 11213}'
./benchpress_cli.py run tao_bench_custom -r client -i '{"server_hostname": "<server-hostname>", "server_memsize": 64, "warmup_time": 3840, "test_time": 720, "server_port_number": 11215}'

Client 2:
./benchpress_cli.py run tao_bench_custom -r client -i '{"server_hostname": "<server-hostname>", "server_memsize": 64, "warmup_time": 3840, "test_time": 720, "server_port_number": 11212}'
./benchpress_cli.py run tao_bench_custom -r client -i '{"server_hostname": "<server-hostname>", "server_memsize": 64, "warmup_time": 3840, "test_time": 720, "server_port_number": 11214}'
./benchpress_cli.py run tao_bench_custom -r client -i '{"server_hostname": "<server-hostname>", "server_memsize": 64, "warmup_time": 3840, "test_time": 720, "server_port_number": 11216}'
......
stderr:

Results Report:
{
  ......
}
Finished running "tao_bench_autoscale": Spawns multiple Tao benchmark servers depending on the CPU core count. After executing this job, please see the tail of benchpress.log for instructions on starting clients. MAKE SURE to start clients within 1 minute. with uuid: 1db2d5f6
```

As you can see, after executing `./benchpress_cli.py run tao_bench_autoscale`, it will show
instructions on what commands to run on each of the client machines. Please copy the commands
to the terminals of the client machines and try your best to run them simultaneously. We
recommend achieving this by using tmux.

If you need to specify one or more of the parameters, please specify them in the positional
argument `-i` of `./benchpress_cli run` command in JSON format. For example, if you would
like to run four TaoBench server instances, use a total of 512GB of memory and your NIC name
is `enP8s6`, then the command would be;

```bash
./benchpress_cli.py run tao_bench_autoscale -i '{"num_servers": 4, "memsize": 512, "interface_name": "enP8s6"}'
```

## Standalone configuration: `tao_bench_standalone`

To start the clients and the server with autoscale on the same benchmarking machine:
```bash
./benchpress_cli.py run tao_bench_standalone
```
All the parameters used with autoscale can be used with standalone except interface_name.

### TaoBench Mini

Use the v1 pair, `tao_bench_v1_mini_prep` and `tao_bench_v1_mini`, the default
Mini job. It is the Mini version of `tao_bench_autoscale`. The v2 pair,
`tao_bench_v2_mini_prep` and `tao_bench_v2_mini`, is the Mini version of the
experimental `tao_bench_autoscale_v2_beta`. All DCPerf Mini jobs are listed in
[README_mini.md](../../README_mini.md).

The prep job fills a 2.25 GiB cache in about 6 minutes and saves it to a file in
`/dev/shm` (see [Memory file for fast warm restart](#memory-file-for-fast-warm-restart)),
and the Mini job loads it and measures for 15 seconds. Run the prep job once per
boot, because `/dev/shm` does not survive a reboot. The two pairs use separate
files, so you can prep and run both on one machine. On 16 cores, the Mini job
takes about 26 s (v1) or 36-47 s (v2), and peak memory is about 1 GiB plus the
2.25 GiB file.

#### Run with benchpress

Install the benchmark first (see [Installation](#installation)), then run:

```
./benchpress_cli.py run tao_bench_v1_mini_prep
./benchpress_cli.py run tao_bench_v1_mini
```

For v2, run `tao_bench_v2_mini_prep` and then `tao_bench_v2_mini`.

#### Run with run_standalone.py

Run the script directly when you need the shortest run and the smallest memory
footprint, for example on an emulator: it skips benchpress's start-up, hooks
and result handling. Run it with the jobs' arguments, as root. For v1:

```
cd <path_to_DCPerf>
# Prep: warm the cache and save it to /dev/shm (about 6 minutes, once per boot)
./packages/tao_bench/run_standalone.py --num-servers=0 --memsize=3 \
  --fast-threads-ratio=0.75 --slow-to-fast-ratio=3 --warmup-time=300 \
  --test-time=10 --num-clients=2 --clients-per-thread=190 --bind-cpu=1 \
  --bind-mem=1 --stats-interval=1000 --port-number-start=11211 --disable-tls=0 \
  --timeout-buffer=60 --num-slow-threads=0 --num-fast-threads=0 \
  --num-client-threads=0 --warmup-timeout-buffer=0 --test-timeout-buffer=0 \
  --postprocessing-timeout-buffer=60 --poll-interval=0.2 \
  --memory-file=/dev/shm/tao_bench_v1_mini_mem --auto-fix-ports=1 \
  --auto-fix-ulimit=1 --skip-hit-rate-check=1 --ipv4=0
# Mini: load the saved cache and measure; the score comes from this run
./packages/tao_bench/run_standalone.py --num-servers=0 --memsize=3 \
  --fast-threads-ratio=0.75 --slow-to-fast-ratio=3 --warmup-time=0 \
  --test-time=15 --num-clients=2 --clients-per-thread=190 --bind-cpu=1 \
  --bind-mem=1 --stats-interval=1000 --port-number-start=11211 --disable-tls=0 \
  --timeout-buffer=8 --num-slow-threads=0 --num-fast-threads=0 \
  --num-client-threads=0 --warmup-timeout-buffer=0 --test-timeout-buffer=0 \
  --postprocessing-timeout-buffer=60 --poll-interval=0.2 \
  --memory-file=/dev/shm/tao_bench_v1_mini_mem --auto-fix-ports=1 \
  --auto-fix-ulimit=1 --skip-hit-rate-check=1 --drop-first-samples=5 \
  --drop-last-samples=2 --ipv4=0 | tee mini.log
```

For v2:

```
cd <path_to_DCPerf>
# Prep: warm the cache and save it to /dev/shm (about 6 minutes, once per boot)
./packages/tao_bench/run_standalone.py --num-servers=0 --memsize=3 \
  --fast-threads-ratio=1.25 --slow-to-fast-ratio=3 --slow-threads-use-semaphore=1 \
  --pin-threads=0 --warmup-time=300 --test-time=15 --num-clients=2 \
  --clients-per-thread=190 --bind-cpu=1 --bind-mem=1 --stats-interval=1000 \
  --port-number-start=11211 --disable-tls=0 --timeout-buffer=60 \
  --num-client-threads=0 --client-wait-after-warmup=5 --warmup-timeout-buffer=5 \
  --test-timeout-buffer=30 --postprocessing-timeout-buffer=60 --poll-interval=0.2 \
  --memory-file=/dev/shm/tao_bench_v2_mini_mem --auto-fix-ports=1 \
  --auto-fix-ulimit=1 --skip-hit-rate-check=1 --ipv4=0
# Mini: load the saved cache and measure; the score comes from this run
./packages/tao_bench/run_standalone.py --num-servers=0 --memsize=3 \
  --fast-threads-ratio=1.25 --slow-to-fast-ratio=3 --slow-threads-use-semaphore=1 \
  --pin-threads=0 --warmup-time=5 --test-time=15 --num-clients=2 \
  --clients-per-thread=190 --bind-cpu=1 --bind-mem=1 --stats-interval=1000 \
  --port-number-start=11211 --disable-tls=0 --timeout-buffer=35 \
  --num-client-threads=0 --client-wait-after-warmup=0 --warmup-timeout-buffer=5 \
  --test-timeout-buffer=30 --postprocessing-timeout-buffer=0 --poll-interval=0.2 \
  --memory-file=/dev/shm/tao_bench_v2_mini_mem --auto-fix-ports=1 \
  --auto-fix-ulimit=1 --skip-hit-rate-check=1 --drop-first-samples=10 \
  --drop-last-samples=2 --ipv4=0 | tee mini.log
```

The Mini job's output ends with a JSON object. The score is its `total_qps` over
683,000, the same score that benchpress reports:

```
    "total_qps": 371815.1,
```

In this example, the score is 371815.1 / 683000 = 0.544.

#### Use less memory

Lower `memsize`, the memory TaoBench uses in GB (default 3). The cache file is
0.75 x `memsize` GiB. Use the same value for a pair's prep job and Mini job, and
compare scores only between runs with the same `memsize`:

```
./benchpress_cli.py run tao_bench_v1_mini_prep -i '{"memsize": "2"}'
./benchpress_cli.py run tao_bench_v1_mini -i '{"memsize": "2"}'
```

`tao_bench_standalone_mini` is an older Mini job with a 0.25 GB cache and no
prep job.

### Result reporting

Once the tao_bench benchmark finishes, benchpress will report the results in JSON format
on the server machine, like the following:

```json
{
  "benchmark_args": [
    "--num-servers={num_servers}",
    "--memsize={memsize}",
    "--interface-name={interface_name}",
    "--port-number-start=11211",
    "--test-time={test_time}",
    "--real"
  ],
  "benchmark_desc": "Spawns multiple Tao benchmark servers depending on the CPU core count. After executing this job, please see the tail of benchpress.log for instructions on starting clients. MAKE SURE to start clients within 1 minute.",
  "benchmark_hooks": [
    "tao_instruction: None",
    "copymove: {'is_move': True, 'after': ['benchmarks/tao_bench/server*.csv', 'tao-bench-server-*.log']}"
  ],
  "benchmark_name": "tao_bench_autoscale",
  "machines": [
    {
      "cpu_architecture": "x86_64",
      "cpu_model": "<CPU name>",
      "hostname": "<server-hostname>",
      "kernel_version": "5.19.0-0_xxxx",
      "mem_total_kib": "393216 KiB",
      "num_logical_cpus": "380",
      "os_distro": "centos",
      "os_release_name": "CentOS Stream 9"
    }
  ],
  "metadata": {
    "L1d cache": "6 MiB (192 instances)",
    "L1i cache": "6 MiB (192 instances)",
    "L2 cache": "192 MiB (192 instances)",
    "L3 cache": "768 MiB (24 instances)"
  },
  "metrics": {
    "fast_qps": 3235784.8206896544,
    "hit_ratio": 0.8832408870106071,
    "num_data_points": 348,
    "role": "server",
    "slow_qps": 427937.3827586206,
    "spawned_instances": 6,
    "successful_instances": 6,
    "total_qps": 3663722.2034482756,
    "score": 5.364
  },
  "run_id": "1db2d5f6",
  "timestamp": 1702658374
}
```

The metric `total_qps` measures TaoBench performance and is the one we care
about the most. `hit_ratio` is expected to be in the range of 0.88 and 0.9,
and there should be 58 * num_servers valid data points. We expect the CPU utilization of
this benchmark to be roughly between 70% and 80%, of which the user utilization
ranges between 15% and 30%.

(The result above is only an example that shows the format of the result report.
It is not a reference score of any particular machine)

On the server machine, benchpress will generate time-series QPS metrics CSV tables
at `benchmark_metrics_<run_id>/server_N.csv` for each TaoBench server instance
under benchpress's folder. There will be individual logs at`
`benchmark_metrics_<run_id>/tao-bench-server-<N>-<yymmdd_HHMMSS>.log` for each
instance.

## Experimental: `tao_bench_autoscale_v2_beta`

### Overview

This is a newly introduced TaoBench workload that aims at providing better
and more stable scalability on servers equipped with ultra high core count CPUs
(>=200 logical cores) and reducing overhead from timer IRQs. If you find your
systems run into bottleneck and get lower-than-expected scores and very low user
CPU utilization (less than 15%), you can try running this job. However, the
results obatined from this job cannot be directly compared with results from the
regular `tao_bench_autoscale` job because this `tao_bench_autoscale_v2_beta`
has some substantial change in the workload logic.

This workload job is marked `beta` because we are still working on analyzing its
change in hot function profile in comparison to the original workload as well as
validating its representativeness to the actual production workload.

### Parameter

In addition to the parameters supported by `tao_bench_autoscale`, this job has
the following **additional** parameters:

  - `slow_threads_use_semaphore` - Whether to use semaphore, instead of
  `nanosleep()` to wait for the incoming requests in the slow threads. Set to 1
  to enable and 0 to disable. Default is 1. Using semaphore will greatly reduce
  the overhead from hardware timer IRQ and thus improving overall performance
  and scalability.
  - `pin_threads` - Pin each thread in TaoBench server to a dedicated CPU logical
  core. This can reduce overhead from threads scheduling especially when the
  number of CPU cores grows. Set to 1 to enable and 0 to disable. Default is 0.
  - `conns_per_server_core` - TCP connections from clients per server CPU core.
  Default is 85. Increasing this will incur more pressure of TCP connections on
  the server and result in lower performance results.

### Usage and reporting

Usage and reporting is the same as the `tao_bench_autoscale` job, please refer to
the guide for the `tao_bench_autoscale` job. Just replace the job name.
A good run of this workload should have about 75~80% of CPU utilization in the steady
state, of which 25~30% should be in userspace.

## Memory file for fast warm restart

TaoBench supports a memory file option that allows the server to persist its
cache state across runs. On the first run, TaoBench fills the cache from scratch
(cold start). On subsequent runs with the same memory file, the server reloads
the pre-filled cache instantly, skipping the lengthy warmup phase.

This uses memcached's native `-e` flag, which mmaps a file for slab storage.
On graceful shutdown (SIGUSR1), memcached saves a `.meta` restart file. On the
next startup with the same memory file, memcached restores all cached items
from the file. A SIGUSR1 graceful shutdown is always tried first when a run
ends, whether or not a memory file is configured; without a memory file there
is no `.meta` file to save, and the servers exit cleanly so their results are
reported as valid.

### Usage

Specify the `memory_file` parameter pointing to a path on a tmpfs filesystem
(e.g. `/dev/shm`):

```bash
./benchpress_cli.py run tao_bench_autoscale -i '{"memory_file": "/dev/shm/tao_bench_mem"}'
```

On the first run, TaoBench will create per-instance memory files at
`/dev/shm/tao_bench_mem.0`, `/dev/shm/tao_bench_mem.1`, etc. When the run
completes, the server is shut down with SIGUSR1 which saves the restart
metadata (a small `.meta` file alongside each memory file).

On subsequent runs with the same `memory_file` path, the server loads all
cached items from the memory files, drastically reducing warmup time.

### /dev/shm sizing

The memory files are stored in `/dev/shm` (tmpfs), which defaults to 50% of
system RAM. When using large `memsize` values, `/dev/shm` may be too small.
TaoBench automatically expands `/dev/shm` when needed (requires root), but
you can also do it manually:

```bash
mount -o remount,size=800G /dev/shm
```

### Parameters

  - `memory_file`: Path prefix for memory files. Each server instance gets a
  suffixed file (e.g. `/dev/shm/tao_bench_mem.0`). Default is empty (disabled).

## Auto-warmup detection

When enabled, TaoBench monitors server statistics during the warmup phase and
automatically signals clients to stop warmup early once the server reaches a
warmed-up state. The `warmup_time` parameter becomes the maximum warmup
duration rather than a fixed duration. It is enabled by default
(`auto_warmup=1`) for `tao_bench_autoscale` and `tao_bench_standalone`;
set `auto_warmup` to 0 to disable it and run the full fixed warmup.

### How it works

The server opens a TCP control port (`port_number_start + 1000`, default 12211)
and monitors the server log output in real time. Warmup is considered complete
when:

1. Hit ratio reaches >= 95% of `target_hit_ratio` (default 0.9, threshold 0.855)
2. QPS stabilizes (coefficient of variation < 5%) over a 2-minute rolling window

When both conditions are met for all server instances, the control port responds
`READY` to client polls. Clients poll the control port every 5 seconds during
warmup, and terminate the warmup phase early when the server reports `READY`.

With a control port, each client executes only once for the combined warmup
plus test duration: the client process keeps running for
`wait_after_warmup + test_time` plus the timeout buffers after warmup
completes, and is then terminated, so connections persist across the
warmup-to-test transition instead of being torn down and re-established.
If the single client process exits on its own during warmup, the client
falls back to one fresh test-phase execution. Without a control port,
clients run separate warmup and test executions as before.

### Usage

It is enabled by default. To disable it and run the full fixed warmup,
set `auto_warmup` to 0:

```bash
./benchpress_cli.py run tao_bench_autoscale -i '{"auto_warmup": 0}'
```

This is most useful combined with the memory file option:

```bash
# Second run with pre-warmed cache + auto-warmup detection
./benchpress_cli.py run tao_bench_autoscale -i '{"memory_file": "/dev/shm/tao_bench_mem", "auto_warmup": 1}'
```

The generated client instructions will automatically include the `control_port`
parameter so clients can poll the server's warmup status.

### Parameters

  - `auto_warmup`: Set to 1 to enable auto-warmup detection. Default is 1 (enabled)
  for `tao_bench_autoscale`, `tao_bench_standalone`, and
  `tao_bench_autoscale_v2_beta`; set to 0 to disable.
  - `target_hit_ratio`: Target hit ratio for warmup completion detection. Default
  is 0.9. Warmup is considered complete when hit ratio reaches 95% of this value.

## Advanced job: `tao_bench_custom`

**NOTE**: We recommend using `tao_bench_autoscale` to start the server as this job
only supports single server instance.

We also provide another job `tao_bench_custom` which exposes more parameters for you
to customize TaoBench runs. It has the following roles and parameters:

* role `server` - used on the server machine
    - `interface_name` - The name of the NIC that connects with the clients. Optional,
    default is `eth0`.
    - `memsize` - Memory capacity in GB. Optional, default is 64.
    - `port_number` - Port to listen to. Optional, default is 11211
    - `warmup_time` - Time to warm up TaoBench server, in seconds. Optional,
    default is 1200
    - `test_time` - Time to stress TaoBench server and measure performance, in seconds.
    Optional, default is 360.
* role `client` - used on the client machine
    - `server_hostname` - The IP address or hostname of the server machine. Mandatory.
    - `server_memsize` - The memory capacity of the server, in GB. Optional, default
    is 64.
    - `clients_per_thread` - Number of client workers to launch per logical CPU core.
    Optional, default is 380. **NOTE**: If `clients_per_thread * (nproc - 6)` is
    greater than 32K, please adjust this parameter to bring down the total client
    connections. For example, if the client machine has 176 logical cores, the maximum
    `clients_per_thread` will be 32768 / (176 - 6) = 192.
    - `server_port_number` - The port to connect to the server. Optional, default
    is 11211
    - `warmup_time` - Time to warm up TaoBench server, in seconds. Optional,
    default is 1200
    - `test_time` - Time to stress TaoBench server and measure performance, in seconds.
    Please make sure `warmup_time` and `test_time` are consistent to what have been
    set on the server side.

For example, if your server machine has 128GB of memory, the NIC name is "enp0s10", and
you want to set the warmup time to 1800s and test time to 540s, the commands will be:

Server:
```bash
./benchpress_cli.py run tao_bench_custom -r server -i '{"interface_name": "enp0s10", "memsize": 128, "warmup_time": 1800, "test_time": 540}'
```

Clients:
```bash
./benchpress_cli.py run tao_bench_custom -r client -i '{"server_hostname": "<server-hostname>", "server_memsize": 128, "warmup_time": 1800, "test_time": 540}'
```

## Deprecated: `tao_bench_64g`

This job is deprecated and no longer recommended to use. `tao_bench_autoscale` is the
preferred way to start TaoBench server and it can give out instructions on what commands
to run on the client machines.

> If the server machine has 64GB of RAM and the CPU has no more than 72 logical
> cores, you can just run the default job `tao_bench_64g`. This job has the
> following roles and parameters:
>
> * role `server` - used on the server machine
>     - `interface_name` -
> * role `client` - used on the client machine
>     - `server_hostname` - The IP address or hostname of the server machine. Mandatory.
>
> Example usage:
>
> On the server machine:
> ```bash
> ./benchpress_cli.py run tao_bench_64g -r server
> ```
>
> On client machines:
> ```bash
> ./benchpress_cli.py run tao_bench_64g -r client \
>     -i '{"server_hostname": "<server-hostname>"}'
> ```
>
> **NOTE**: If the number of logical cores multiplied by 380 is greater than 32K on the
> client machines, you will need to adjust `clients_per_thread` parameter on the client side
> such that clients_per_thread * (NPROC - 6) is less than 32768 (NPROC is the number of
> logical cores). In this case you will need to use `tao_bench_custom` job on the clients.
> Please refer to `tao_bench_custom` below.

> ### Reporting and Measurement
>
> Once the tao_bench benchmark finishes, benchpress will report the results in JSON format
> on the server machine, like the following:
>
> ```json
> {
>   "benchmark_args": [],
>   "benchmark_desc": "Tao benchmark using 64GB memory. MAKE SURE to start clients within 1 minute.",
>   "benchmark_name": "tao_bench_64g",
>   "machines": [
>     {
>       "cpu_architecture": "<arch: x86_64 or aarch64>",
>       "cpu_model": "<CPU model name>",
>       "hostname": "<hostname>",
>       "kernel_version": "5.6.13",
>       "mem_total_kib": "65385740 KiB",
>       "num_logical_cpus": "50",
>       "os_distro": "centos",
>       "os_release_name": "CentOS Stream 8"
>     }
>   ],
>   "metadata": {
>     "L1d cache": "32K",
>     "L1i cache": "32K",
>     "L2 cache": "1024K",
>     "L3 cache": "36608K"
>   },
>   "metrics": {
>     "fast_qps": 681564.6862068963,
>     "hit_ratio": 0.8996873753935061,
>     "num_data_points": 58,
>     "role": "server",
>     "slow_qps": 75992.55517241379,
>     "total_qps": 757557.2413793101
>   },
>   "run_id": "8168af24",
>   "timestamp": 1649914173
> }
>
> ```

# Troubleshooting

## Build error related to Boost, numpy and `PyArray_Descr`

If TaoBench failed to install and you find the following build error near the end of the
output:

```
libs/python/src/numpy/dtype.cpp: In member function ‘int boost::python::numpy::dtype::get_itemsize() const’:
libs/python/src/numpy/dtype.cpp:101:83: error: ‘PyArray_Descr’ {aka ‘struct _PyArray_Descr’} has no member named ‘elsize’
  101 | int dtype::get_itemsize() const { return reinterpret_cast<PyArray_Descr*>(ptr())->elsize;}
      |                                                                                   ^~~~~~
...failed gcc.compile.c++ bin.v2/libs/python/build/gcc-11/release/debug-symbols-on/link-static/pch-off/python-3.9/threading-multi/visibility-global/numpy/dtype.o...
gcc.compile.c++ bin.v2/libs/python/build/gcc-11/release/debug-symbols-on/link-static/pch-off/python-3.9/threading-multi/visibility-global/numpy/numpy.o
```
This is because the Boost library that came with Folly is not compatible with Numpy 2.0.
Please resolve the build error by downgrading your Numpy to 1.26 (by running
`pip3 install 'numpy<2'`>).

## Cannot assign requested address on the clients

First, please make sure the open files limit (`ulimit -n`) on your system is large enough.
We recommend at least 1M for this limit.

If the error still exists after raising the open files limit, please reduce the value of
`clients_per_thread` parameter in your client commands. By default this parameter is set
to the lower of `380` or `floor(32768 / (NPROC - 6))` (`NPROC` is the number of logical
cores on your client node). On some systems you might need to reduce this value to even
lower to avoid (e.g. half of the default value) the "cannot assign requested address" error.

## TLS connection error: (null)

If (one of) the clients exits early and has the error message of "TLS connection error: (null)",
it's likely due to there's a Memcached service running and taking the port 11211 on the server
machine. In this case, please try stopping the Memcached service and relaunch TaoBench
benchmark.
