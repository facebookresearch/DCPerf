<!--
Copyright (c) Meta Platforms, Inc. and affiliates.

This source code is licensed under the MIT license found in the
LICENSE file in the root directory of this source tree.
-->
# DjangoBench V2

DjangoBench V2 uses Django + uWSGI + HAProxy + CassandraDB + Thrift RPC to run a
synthetic website aiming to represent IG Django production workload. This workload
will push CPU utilization to  85~95% and measure the max transaction rate it
can achieve.

## Key Features in V2

- **Enhanced Endpoints**: `feed_timeline`, `clips`, `bundle_tray`, `inbox`, and `seen`
  endpoints with more realistic data processing logic, replacing the old pure-synthetic
  ICacheBuster.
- **Thrift RPC Backend**: Mock Thrift servers provide realistic backend service calls
- **Dynamic Load Generation**: wrk-based load generator with entity ID tracking for
  realistic /seen requests
- **JIT Support**: Cinder JIT compilation support for x86 and AArch64 platforms
- **Dual Interpreter Support**: Choose between CPython and Cinder interpreters

For more details about DjangoBench V2's software architecture, please refer to
the doc [here](srcs/proxygen_binding/README.md)

## System Requirements

Django workload can have two configurations. The most recommended one requires two machines:
one for running Cassandra DB and thrift server (DB server machine), the other for running the django server
and client (benchmarking machine).
Another configuration is the standalone config which is to run all components
on the same machine.

We recommend placing the DB server machine and the benchmarking machine within the same network
and maintain the ping latency between them to be in the range of 0.1 and 0.15ms.

In addition, we require a series of ports to be available:

* Cassandra DB node:
  * Cassandra CQL port: 9042
  * Thrift RPC load balancer port: 9090
  * Thrift backend server ports: `[9091, 9091 + thrift_server_workers - 1]`,
    using the resolved worker count (see [Worker sizing](#worker-sizing)).
* Clientserver node:
  * Main HTTP server port: 8000
  * Load balancer stats port: 8001 (configurable via `-T`)
  * Memcached port: 11811
  * Server worker backends use Unix sockets by default, so the `base_port` worker range
    is not required. TCP worker mode is still available with `--worker-transport tcp`
    and uses the range \[`base_port`, `base_port` + `server_workers`).

## Install django workload

On both of the machines:

```
./benchpress_cli.py install django_workload_default
```

## Run django workload

### Start Cassandra DB and Thrift server

On the DB server machine:

```
./benchpress_cli.py run django_workload_default -r db
```
This should run indefinitely. You will see a lot of `java` processes running, and you can check
if Cassandra has started up successfully by running `lsof -i -P -n | grep 9042`. Cassandra will also
output log at `benchmarks/django_workload/cassandra.log`. You can also check the existence of
thrift server workers by running `pgrep -af thrift_server`.

If you would like Cassandra DB to bind a custom address, please use the following command:

```
./benchpress_cli.py run django_workload_default -r db -i '{"bind_ip": "<ip_addr>"}'
```

This is useful when the output of `hostname -i` does not return a reachable IP address or is not the
address you would like to use. Please see more details in [Troubleshooting](#troubleshooting).

Thrift server workers default to [automatic memory-aware sizing](#worker-sizing)
on the DB host. To override the automatic count:

```
./benchpress_cli.py run django_workload_default -r db -i '{"thrift_server_workers": 16}'
```

### Start benchmarking

On the django benchmarking machine (where the django server and client are run):

```
./benchpress_cli.py run django_workload_default -r clientserver -i '{"db_addr": "<db-server-ip>"}'
```
Note that `<db-server-ip>` has to be an IP address, hostname will not work.

### Using standalone configuration

To run the server, client and database on the same benchmarking machine:
```
./benchpress_cli.py run django_workload_default -r standalone
```

### Worker sizing

By default, `run.sh` sizes HTTP server workers, client concurrency and Thrift
server workers with:

```text
max(1, min(nproc, floor(MemAvailable in GiB)))
```

`nproc` is the number of CPUs available to the process. `MemAvailable` comes
from `/proc/meminfo`, converted to GiB by dividing its kB value by 1,048,576.
The runner samples available memory once, before starting services, and uses
the resulting count for each automatic worker setting on that host. For
example, 72 available CPUs and 51.9 GiB of available memory select 51 workers.

In a two-host configuration, the benchmarking host sizes its HTTP workers and
client concurrency from its own available memory; the DB host independently
sizes its Thrift workers. In standalone mode, all three settings use the same
snapshot and count.

A worker setting of `0` selects automatic sizing. Positive explicit counts
override both the memory and CPU caps. For direct `run.sh` use, set `-w` for
HTTP server workers, `-x` for client concurrency and `--thrift-server-workers`
for Thrift workers. With Benchpress, `django_workload_custom` exposes
`server_workers` and `client_workers`, `django_workload_mini` exposes
`server_workers`, and the `db` and `standalone` roles of
`django_workload_default` expose `thrift_server_workers`.

### Selecting Python Interpreter

DjangoBench V2 supports two Python interpreters:
- **Cinder** (default): Meta's performance-oriented Python runtime with JIT support
- **CPython**: The standard Python interpreter

As of April 2026, Cinder with JIT can work with ARM CPUs, so we recommend using Cinder+JIT
across the board with the `django_workload_default` job. The separate `django_workload_arm` job
is no longer needed.

To specify which interpreter to use, add the `interpreter` parameter to your command:

```
# Run with Cinder (default)
./benchpress_cli.py run django_workload_default -r standalone

# Run with CPython
./benchpress_cli.py run django_workload_default -r standalone -i '{"interpreter": "cpython"}'

# Run with Cinder without JIT
./benchpress_cli.py run django_workload_default -r standalone -i '{"interpreter": "cinder", "use_jit": 0}'
```

When running with a separate database server:

```
# Run with Cinder and JIT (default)
./benchpress_cli.py run django_workload_default -r clientserver -i '{"db_addr": "<db-server-ip>"}'

# Run with CPython
./benchpress_cli.py run django_workload_default -r clientserver -i '{"db_addr": "<db-server-ip>", "interpreter": "cpython", "use_jit": 0}'
```

The interpreter type will be reported in the benchmark results, allowing for performance comparison
between CPython and Cinder.

### Enabling/Disabling JIT

When JIT is enabled, the following environment variables are set automatically:

- `PYTHONJIT=1`
- `PYTHONJITWRITEPROFILE=/tmp/cinder-jit.profile`
- `PYTHONJITPROFILEINTERP=1`
- `PYTHONJITPROFILEINTERPPERIOD=10`
- `PYTHONJITDUMPSTATS=1`
- `PYTHONJITALLSTATICFUNCTIONS=1`

To explicitly control JIT:

```
# Enable JIT (default for django_workload_default)
./benchpress_cli.py run django_workload_default -r standalone -i '{"use_jit": 1}'

# Disable JIT
./benchpress_cli.py run django_workload_default -r standalone -i '{"use_jit": 0}'
```

**Note**: JIT will not enable when using CPython interpreter regardless of the `use_jit` setting.

### Skipping Data Generation

If you have previously run DjangoBench and want to reuse the existing data in Cassandra,
you can skip the data generation step to save time:

```
./benchpress_cli.py run django_workload_default -r standalone -i '{"skip_datagen": 1}'
```

This is useful for:
- Repeated benchmark runs on the same dataset
- Quick iteration during development
- Testing configuration changes without regenerating data

### DjangoBench Mini

`django_workload_mini` is the Mini version of `django_workload_default`. It
reuses the database that the full job builds, warms the server for 60 seconds,
then measures for 15 seconds. On 16 cores, it takes about 114-125 s and peak
memory is about 14-15 GiB. All DCPerf Mini jobs are listed in
[README_mini.md](../../README_mini.md).

#### Run with benchpress

Build the database once with a full run on a real machine. It is stored in
`/data/cassandra/data`; copy that folder to the test machine if it is a
different one:

```
./benchpress_cli.py run django_workload_default -r standalone
```

Then run the Mini job:

```
./benchpress_cli.py run django_workload_mini -r standalone
```

#### Run with run.sh

Run the script directly when you need the shortest run and the smallest memory
footprint, for example on an emulator: it skips benchpress's start-up, hooks
and result handling. Run it with the job's arguments, as root:

```
cd <path_to_DCPerf>
./benchmarks/django_workload/bin/run.sh -r standalone -d 15S -i 1 -p 0 \
  -l ./siege.log -s urls.txt -c 127.0.0.1 -S --interpreter cinder --use-async 1 \
  --base-port 16668 -T 8001 -w 0 --thrift-server-workers 0 \
  --cassandra-heap 1536M --warmup-duration 60S --use-jit 1 | tee mini.log
```

The normalized score is the `Transaction rate` line of the output divide by 958, the same formula
that benchpress uses:

```
Transaction rate:        1668.64 trans/sec ---- RSD 0
```

In this example, the score is 1668.64 / 958 = 1.742.

#### Use less memory

Run fewer uWSGI workers with `server_workers` (`-w` for `run.sh`). The default,
`0`, uses [automatic memory-aware sizing](#worker-sizing). Each worker takes
about 0.57 GB; with 2 workers, the job uses about 3.8 GB:

```
./benchpress_cli.py run django_workload_mini -r standalone -i '{"server_workers": "2"}'
```

### Parameters

We provide the following parameters you can customize for DjangoBench workload:

For `django_workload_default`:

* Role `clientserver`:
  * `db_addr` \- **required**, IP address of the Cassandra server
  * `duration` \- Duration of each iteration of test, default `5M` (5 minutes)
  * `iterations` \- Number of iterations to run, default 7
  * `reps`: Number of requests (per client worker) that the load generator will send in each iteration.
    This is useful when you want to run the benchmark with a fixed number of requests rather than
    a fixed duration.  Unlike the behavior of Siege, now the total number of requests that wrk will send
    will be `reps`, _not_ `reps * iterations`.
  * `interpreter` \- Which python interpreter to use: choose between `cpython` or `cinder`.
    Defaults to `cinder` for `django_workload_default` on x86 and ARM.
  * `use_async` \- If this is set to 1, DjangoBench will use the asynchronous server stack with
    load balancing; set to 0 means using the traditional stack. Defaults to 1.
  * `use_jit` \- If this is set to a positive number, enables Cinder JIT.
    Defaults to 1 for `django_workload_default` on x86 and ARM.
  * `base_port` \- Starting port that the HTTP server workers will listen to.
    In TCP worker mode, the range of `[base_port, base_port + server_workers)`
    must be available, using the resolved worker count. Defaults to 16668.
  * `stats_port` \- Load balancer stats port. Defaults to 8001.
* Role `db`:
  * `bind_ip` \- IP address that Cassandra will bind to. Defaults to the first IP from `hostname -i`.
  * `thrift_server_workers` \- Number of Thrift RPC server workers. Defaults to `0`
    for [automatic memory-aware sizing](#worker-sizing) on the DB host.
* Role `standalone`:
  * Same as role `clientserver` except not having `db_addr`
  * Also includes `thrift_server_workers` from role `db`
* Role `server`:
  * Same as role `clientserver` except not having `duration`, `iterations`, and `reps`

For `django_workload_custom`:

* Role `clientserver`, there are these extra parameters:
  * `server_workers` \- Number of server workers, required. Use `0` for automatic sizing.
  * `client_workers` \- Client concurrency, required. Use `0` for automatic sizing.

### Command Line Options (run.sh)

When running the benchmark directly via `run.sh`, the following options are available:

| Option | Description | Default |
|--------|-------------|---------|
| `--interpreter` | Python interpreter (`cpython` or `cinder`) | `cpython` |
| `--use-async` | Enable async mode with load balancing (0 or 1) | `1` |
| `--base-port` | Base port for HTTP server workers | `16668` |
| `-w` | Number of HTTP server workers | `0` (automatic memory-aware sizing) |
| `-x` | Client concurrency | `0` (automatic memory-aware sizing) |
| `--thrift-server-workers` | Number of Thrift server workers | `0` (automatic memory-aware sizing) |
| `--use-jit` | Enable Cinder JIT (positive number to enable) | `0` |
| `--skip-datagen` | Skip data generation (1 to skip) | `0` |
| `--warmup-duration` | Real workload warmup before measured iterations | disabled |

Example:
```bash
./run.sh -r standalone --interpreter cinder --use-jit 1 --skip-datagen 0
```



## Reporting

Once the benchmark finishes on the django benchmarking machine, benchpress will
report the results in JSON format like the following. `Transaction rate_trans/sec`
is the metric that measures performance.:

```
{
  "benchmark_args": [],
  "benchmark_desc": "Default run for django-workload",
  "benchmark_hooks": [],
  "benchmark_name": "django_workload_default",
  "machines": [
    {
      "cpu_architecture": "x86_64",
      "cpu_model": "Intel(R) Xeon(R) Platinum 8321HC CPU @ 1.40GHz",
      "hostname": "<hostname>",
      "kernel_version": "5.6.13-0_fbk19_6064_gabfd136bb69a",
      "mem_total_kib": "65386044 KiB",
      "num_logical_cpus": "52",
      "os_distro": "centos",
      "os_release_name": "CentOS Stream 8"
    }
  ],
  "metadata": {
    "L1d cache": "32K",
    "L1i cache": "32K",
    "L2 cache": "1024K",
    "L3 cache": "36608K"
  },
  "metrics": {
    "Availability_%": 100.0,
    "Concurrency": 61.90999999999999,
    "Data transferred_MB": 474.424,
    "Elapsed time_secs": 299.22400000000005,
    "Failed transactions": 0.0,
    "Interpreter": "cinder",
    "Longest transaction": 0.244,
    "P50_secs": 0.07,
    "P90_secs": 0.11000000000000001,
    "P95_secs": 0.12,
    "P99_secs": 0.14,
    "Response time_secs": 0.07,
    "Shortest transaction": 0.03,
    "Successful transactions": 251285.2,
    "Throughput_MB/sec": 1.5879999999999999,
    "Transaction rate_trans/sec": 839.7880000000001,
    "Transactions_hits": 251285.0,
    "URL_hit_percentages_/bundle_tray": 15.013,
    "URL_hit_percentages_/clips": 10.0,
    "URL_hit_percentages_/feed_timeline": 29.988,
    "URL_hit_percentages_/inbox": 10.019,
    "URL_hit_percentages_/seen": 4.991,
    "URL_hit_percentages_/timeline": 29.988,
    "score": 0.875782881
  },
  "run_id": "5b0b9b15",
  "timestamp": 1651108577
}
```

Note the `Interpreter` field in the metrics section, which indicates which Python interpreter
was used for the benchmark.

## Troubleshooting

### Checking logs

DjangoBench will produce a series of logs when running the benchmark
in these paths (based on the DCPerf repo's root folder):

- Load-balanced asynchronous server related:
  * `benchmarks/django_workload/django-workload/django-workload/lb.log`
  * `benchmarks/django_workload/django-workload/django-workload/log_load_balancer/*.log`
- Traditional uWSGI synchronous server log:
  * `benchmarks/django_workload/django-workload/django-workload/django-uwsgi.log`
- Wrk log:
  * `benchmarks/django_workload/django-workload/client/*.log`
  * `/tmp/wrk_out_*`
- Cassandra and memcached log:
  * `benchmarks/django_workload/cassandra.log`
  * `benchmarks/django_workload/memcached.log`
- Thrift server logs:
  * `benchmarks/django_workload/django-workload/django-workload/django_workload/thrift/*.log`

After the benchmark finishes, benchpress will move all these logs into the
`benchmark_metrics_<run_id>` folder. If benchpress did not finish and exited
unexpectedly, please find the logs in the paths mentioned above.

### Cassandra could not start

If Cassandra could not start and quits soon after launching, please look at
`benchmarks/django_workload/cassandra.log` to see if there's any error message.

One common error you might see is "Unable to find java executable.
Check JAVA_HOME and PATH environment variables". This is because Cassandra
could not find JVM in your system. If this happens, please manually export
the environment variable `JAVA_HOME` setting it to the path to your JVM.


You may also encounter the error message "The stack size specified is too small, Specify at least 456k".
To resolve this issue, add the following configuration to the end of
`benchmarks/django_workload/apache-cassandra/conf/cassandra-env.sh`:
```shell
JVM_OPTS="$JVM_OPTS -Xss512k"
```
This adjustment will increase the stack size to a sufficient value.

### Cassandra IP binding

By default, Django benchmark decides which IP address to have Cassandra bind by
looking at `hostname -i`. If `hostname -i` multiple IP addresses, Django benchmark
will choose the first one. This may not work sometimes and cause the following
issues:

1. Cassandra exits prematurely and the log mentions "Unable to bind to address"

2. Cassandra runs normally but the django benchmarking machine cannot connect to
Cassandra DB.

In this case, please start Cassandra DB by running the following command:

```
./benchpress_cli.py run django_workload_default -r db -i '{"bind_ip": "<host-ip>"}'
```
Where `<host-ip>` is the IP address that Cassandra is supposed to bind and the
benchmarking machine can connect to.

### Load generator options

DjangoBench uses [wrk](https://github.com/wg/wrk) as the load generator, which is a modern
HTTP benchmarking tool capable of generating significant load with a single multi-threaded
process.

By default, the benchmark runs for a fixed duration (5 minutes per iteration). However,
you can also run the benchmark with a fixed number of requests instead:

```
./benchpress_cli.py run django_workload_default -r clientserver -i '{"db_addr": "<db-server-ip>", "reps": <REPS>, "iterations": <ITER>}'
```

`<REPS>` is the number of repetitions or requests per CPU core and `<ITER>` is
the number of iterations to run (default is 7).

If you do not wish to change the number of iterations, then run the following:

```
./benchpress_cli.py run django_workload_default -r clientserver -i '{"db_addr": "<db-server-ip>", "reps": <REPS>}'
```

### Thrift server issues

If you encounter issues with the Thrift RPC servers:

1. **Thrift servers not starting**: Check if port 9090 and the backend range
   `[9091, 9091 + thrift_server_workers - 1]` are available, using the resolved
   worker count. You can adjust the number of workers with `thrift_server_workers`.

2. **HAProxy load balancer issues**: Check the HAProxy configuration and logs in
   the thrift directory.

3. **Connection timeouts**: Ensure the Thrift servers are running and accessible
   from the Django server.

### Cinder-specific issues

**Note**: Cinder JIT is supported on both x86 and AArch64 platforms.

If you encounter issues when running with the Cinder interpreter:

1. **Cinder build failures**: If Cinder fails to build during installation, make
sure you have all the necessary build dependencies installed. You may need to
install additional development packages.

2. **Virtual environment issues**: If there are problems with the Cinder virtual
environment, you can manually check if it was created correctly by looking for
the `venv_cinder` directory in the django-workload installation.

3. **JIT not activating**: Ensure `use_jit` is set to a positive number and you're
using the `cinder` interpreter. Check for JIT-related messages in the server logs.

4. **Performance differences**: Cinder may show different performance
characteristics compared to CPython. This is expected and can be used to
evaluate the performance benefits of Cinder for Django workloads.

### Load generator overload

If you notice the wrk load generator becoming overloaded (high CPU usage on the client),
the benchmark automatically limits ID extraction from responses to reduce overhead.
IDs are only extracted when the total collected IDs fall below a low watermark (100 by default).

### Port conflicts

If you encounter port conflicts, you can adjust the following ports:
- `--base-port`: Starting port for HTTP workers (default 8001)
- `-T`: HAProxy stats port (default 16668)
- Thrift server ports are automatically allocated starting from 9091

To check for port availability before starting:
```bash
lsof -i -P -n | grep -E ':(8000|8001|9042|9090|16668)'
```
