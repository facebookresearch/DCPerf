# Adsim
Adsim is a benchmark designed to represent machine learning (ML) inference workloads in a client-server architecture. It operates in two distinct roles: **client** and **server**.
- **Server:** Listens on a specified port and awaits incoming requests.
- **Client:** Sends inference requests to the server.

## Installation
To install Adsim, execute the following command:
```bash
./benchpress -b ai install adsim_inference_a
```

On x86_64, the install builds PyTorch's C++ libraries from source as static libraries (`build-libtorch-static.sh`), with the release and build options of the PyPI wheel, and links them and MKL into one `adsim_server_torch` binary. This takes about 6 GB of disk and a few minutes of build time on a large host. libtorch and the server are compiled by clang with a sample profile of `adsim_server_torch` serving `adsim_inference_a` (`profiles/adsim_server_torch.prof.gz`, `-fprofile-sample-use`), so the compiler lays out each function's code along its measured common path and inlines the hot calls, as profile-guided builds of large C++ servers commonly do. The line tables the profile needs make `adsim_server_torch` about 2.5 GB. Set `ADSIM_SAMPLE_PROFILE=` (empty) at install time to build without the profile. The link also wraps MKL's check that the CPU is Intel's, so MKL runs its AVX-512 kernels on AMD CPUs too. On aarch64, the server loads the wheel's shared libraries.

## Run Adsim
### Job - `adsim_inference_a`

The `adsim_inference_a` job simulates the inference workload for Model A. Like a GPU inference server that batches requests, its server batches requests before their model work:
- Each request arrives through `TensorDeser` and decoding `Decompress`, then waits in `BatchQueue`, which closes a batch at every multiple of 21.56 ms, so a request waits up to 21.56 ms at any load.
- When the batch closes, one of the queue's threads deserializes the whole batch (`TensorDeser`) before its requests continue.
- Each request then runs the CPU part of the model: `TorchScriptOps` (including the dense layers, as `linear` ops on MKL) and `Embedding`. Meanwhile, the queue's threads run the batch's GPU-side work: `Rebatch`, a `TorchScriptOps` program that launches the GPU branch, and `GpuSpinWait`, which spins as a server's threads do while they wait for the GPU.
- `BatchMerge` waits for every request in the batch and for the GPU-side work, merges the batch's results (`TorchScriptOps` and `GpuSpinWait`), serializes the response (`Serialize`), and then waits before it releases the batch's requests together.

Each request draws its number of examples from `examples_model_a.dist`, a histogram of examples per request. The batch-level work and the final wait grow with the batch's total examples, so latency rises with load. The `TorchScriptOps` kernels run ATen operators through libtorch, so the server is `adsim_server_torch` (`--server-binary adsim_server_torch`), which the install builds next to `adsim_server`. To configure the client-server benchmark, follow these steps:
1. Start the server
~~~bash
# Setup the server
./benchpress -b ai run adsim_inference_a -r server
~~~
2. Start the client
~~~bash
# Setup the client
./benchpress -b ai run adsim_inference_a -r client --role_input='{"server_ip":"<server-ip>"}'
~~~

The client searches for the QPS whose p99 latency is closest to 150 ms, with request size multiplier 1. Each search point runs for 120 seconds, and a search can take more than 30 minutes, so the client timeout is 3600 seconds.

The server has these options:
- The server runs on 48 logical CPUs (`num_cpus=48`). It takes whole SMT cores in ascending CPU order from the CPUs that benchpress may use, so `taskset -c <cpus> ./benchpress ...` chooses where the server runs. The server fails to start if fewer CPUs are available. Set `num_cpus=0` to use all of them.
- The server spans the host's NUMA nodes (`spread_numa_nodes=1`, which passes `--spread-numa-nodes 1` to `run_adsim.py`): it takes an equal share of its CPUs from each NUMA node, in the same order, and interleaves its memory across them with `numactl`. On a two-socket host with one NUMA node per socket, the server gets 12 cores of each socket. Set `spread_numa_nodes=0` to take the CPUs in ascending order with the default memory policy.
- OpenMP and MKL run on one thread in the server (`omp_threads=1`, which sets `OMP_NUM_THREADS` and `MKL_NUM_THREADS`), so each request thread runs its MKL calls itself. Set `omp_threads=0` to keep their defaults.
- The server's fbthrift sends replies with `EventBase::runInEventBaseThread` instead of the IO thread's reply queue (`reply_via_event_base=1`, which passes `--thrift_reply_via_event_base` to the server). `build-deps.sh` adds the flag to fbthrift with `patches/fbthrift-reply-via-event-base.patch`. Set `reply_via_event_base=0` to use the reply queue, fbthrift's default.

## Reporting and Measurement
After the adsim benchmark finishing, benchpress will report the results in
JSON format like the following:

```json
{
  "benchmark_args": [
    "client",
    "--server ::1",
    "--port 10086",
    "--workers 20",
    "--runtime 120",
    "--criteria P99",
    "--latency 150",
    "--timeout 3600",
    "--mode ai",
    "--ai-request-size-multiplier 1"
  ],
  "benchmark_desc": "Benchmark for Model Inference Workload, with ATen ops from libtorch (P99 150 ms, server on 48 CPUs)",
  "benchmark_hooks": [
    "perf: None",
    "fb_stop_dynologd: None",
    "fb_chef_off_turbo_on: None"
  ],
  "benchmark_name": "adsim_inference_a",
  "machines": [
    {
      "cpu_architecture": "x86_64",
      "cpu_model": "<CPU-name>",
      "hostname": "<host-name>",
      "kernel_version": "6.4.3-0_xxxxx",
      "mem_total_kib": "2377089692 KiB",
      "num_cpus_usable": 384,
      "num_logical_cpus": "384",
      "os_distro": "centos",
      "os_release_name": "CentOS Stream 9",
      "threads_per_core": "2"
    }
  ],
  "metadata": {
    "L1d cache": "6 MiB (192 instances)",
    "L1i cache": "6 MiB (192 instances)",
    "L2 cache": "192 MiB (192 instances)",
    "L3 cache": "768 MiB (24 instances)"
  },
  "metrics": {
    "final_achieved_qps": 2533.61,
    "final_latency_msec": 43.868,
    "final_requested_qps": 2533.0,
    "success": true,
    "target_latency_msec": 100.0,
    "target_latency_percentile": "P99"
  },
  "run_id": "ad65e3d5",
  "timestamp": 1755091757,
}
```
The `metrics` section contains the key performance indicators for the Adsim benchmark:
- **`final_achieved_qps`**: The final achieved queries per second (QPS) measured on the server.
- **`final_requested_qps`**: The final requested QPS as issued by the client.
- **`average_latency_msec`**: The average latency per request, measured in milliseconds.
