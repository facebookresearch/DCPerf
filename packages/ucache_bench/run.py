#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

"""
UcacheBench benchmark runner.

This script provides a Python interface to run the ucachebench server and client
binaries. It aligns with the gflags defined in the C++ implementations:
- Server: main.cpp, UcacheBenchRpcServer.cpp
- Client: UcacheBenchClient.cpp

Usage:
    # Run server
    ./run.py server --memory-mb=1024 --port=11212 --real

    # Run client
    ./run.py client --server-host=localhost --server-port=11212 --real
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import cea.chips.benchpress.packages.ucache_bench.affinity as affinity
    import cea.chips.benchpress.packages.ucache_bench.runtime as runtime
elif __package__:
    from . import affinity, runtime  # @manual
else:
    import affinity  # @manual=//cea/chips/benchpress/packages/ucache_bench:affinity
    import runtime  # @manual=//cea/chips/benchpress/packages/ucache_bench:runtime


BENCHPRESS_ROOT: pathlib.Path = pathlib.Path(os.path.abspath(__file__)).parents[2]
UCACHE_BENCH_DIR: str = os.environ.get(
    "UCACHE_BENCH_DIR",
    os.path.join(BENCHPRESS_ROOT, "benchmarks", "ucache_bench"),
)
AFFINITIZE_NIC_SYSTEM_PATH: str = "/usr/local/bin/affinitize_nic"
NIC_SETUP_LOCK_PATH: str = "/tmp/ucache_bench_nic_setup.lock"

# Constants
MEM_USAGE_FACTOR = 0.75  # to prevent OOM

# Size thresholds for preset configs (in MB)
# Small: ~50GB, Medium: ~100GB, Large: ~200GB
SMALL_MEMORY_THRESHOLD = 75000
MEDIUM_MEMORY_THRESHOLD = 150000


def calculate_hash_power(memory_mb: int) -> int:
    """Calculate appropriate hash_power based on memory size.

    Hash power determines the hash table size (2^hash_power buckets).
    We scale it based on memory to balance memory usage and performance.

    Recommended mappings based on preset configs:
    - Small (~50GB): hash_power=26 (64M buckets)
    - Medium (~100GB): hash_power=28 (256M buckets)
    - Large (~200GB): hash_power=32 (4B buckets)

    Args:
        memory_mb: Memory size in MB

    Returns:
        Appropriate hash_power value
    """
    if memory_mb < SMALL_MEMORY_THRESHOLD:
        # Small config: ~50GB memory
        return 26
    elif memory_mb < MEDIUM_MEMORY_THRESHOLD:
        # Medium config: ~100GB memory
        return 28
    else:
        # Large config: ~200GB memory
        return 32


def calculate_num_threads(memory_mb: int, provided_threads: int, n_cores: int) -> int:
    """Calculate appropriate number of threads based on memory size.

    Args:
        memory_mb: Memory size in MB
        provided_threads: User-provided thread count (0 = auto)
        n_cores: Number of available CPU cores

    Returns:
        Appropriate thread count
    """
    if provided_threads > 0:
        return provided_threads

    # Auto-scale based on memory size
    if memory_mb < SMALL_MEMORY_THRESHOLD:
        # Small config: ~64 threads
        return min(64, max(1, n_cores))
    elif memory_mb < MEDIUM_MEMORY_THRESHOLD:
        # Medium config: ~64 threads
        return min(64, max(1, n_cores))
    else:
        # Large config: ~128 threads
        return min(128, max(1, n_cores))


def calculate_num_proxies(memory_mb: int, provided_proxies: int, n_cores: int) -> int:
    """Calculate appropriate number of proxy threads based on memory size.

    Args:
        memory_mb: Memory size in MB
        provided_proxies: User-provided proxy count (0 = auto)
        n_cores: Number of available CPU cores

    Returns:
        Appropriate proxy thread count
    """
    if provided_proxies > 0:
        return provided_proxies

    # Auto-scale based on memory size
    if memory_mb < SMALL_MEMORY_THRESHOLD:
        # Small config: ~32 proxies
        return min(32, n_cores)
    elif memory_mb < MEDIUM_MEMORY_THRESHOLD:
        # Medium config: ~32 proxies
        return min(32, n_cores)
    else:
        # Large config: ~64 proxies
        return min(64, n_cores)


@dataclass(frozen=True)
class CommandResult:
    command: list[str]
    stdout: str
    returncode: int
    timed_out: bool
    timeout: float | None

    def check(self) -> None:
        if self.timed_out:
            if self.timeout is None:
                raise RuntimeError("timed-out command is missing its timeout")
            raise subprocess.TimeoutExpired(
                self.command,
                self.timeout,
                output=self.stdout,
            )
        if self.returncode != 0:
            raise subprocess.CalledProcessError(
                self.returncode,
                self.command,
                output=self.stdout,
            )


@dataclass(frozen=True)
class ClientSummary:
    warmup_operations: int
    warmup_set_successes: int
    warmup_set_errors: int
    warmup_tail_set_errors: int
    total_operations: int
    qps: float
    get_operations: int
    get_hits: int
    get_misses: int
    get_errors: int
    set_operations: int
    set_successes: int
    set_errors: int
    latencies_ms: tuple[float, float, float, float]
    refill_operations: int = 0
    server_population: bool = False


def run_cmd(
    cmd: list[str], timeout: float | None = None, for_real: bool = True
) -> CommandResult:
    print(" ".join(cmd))
    if not for_real:
        return CommandResult(cmd, "", 0, False, timeout)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    timed_out = False
    try:
        stdout, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.terminate()
        try:
            stdout, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, _ = proc.communicate()
    return CommandResult(
        cmd,
        stdout,
        proc.returncode if proc.returncode is not None else -1,
        timed_out,
        timeout,
    )


def _required_match(pattern: str, text: str, name: str) -> re.Match[str]:
    match = re.search(pattern, text, flags=re.MULTILINE | re.DOTALL)
    if match is None:
        raise ValueError(f"client output is missing {name}")
    return match


def parse_client_summary(stdout: str) -> ClientSummary:
    marker = "=== UcacheBench Results ==="
    if marker not in stdout:
        raise ValueError("client output is missing the final results summary")
    summary = stdout.rsplit(marker, 1)[1]
    if "BENCHMARK PHASE:" not in summary:
        raise ValueError("client output is missing the benchmark phase")
    warmup, benchmark = summary.split("BENCHMARK PHASE:", 1)
    server_population = bool(
        re.search(
            r"WARMUP_RESULT reason=server_population resident_keys=[1-9]\d* get_keys=[1-9]\d*",
            stdout,
        )
    )

    if "Status: Disabled" in warmup or server_population:
        warmup_values = (0, 0, 0, 0)
    else:
        warmup_match = _required_match(
            r"Operations:\s+(\d+)\s+\([^\n]+\).*?"
            r"SET Successes:\s+(\d+).*?SET Errors:\s+(\d+).*?"
            r"SET Errors \(warmup tail\):\s+(\d+)",
            warmup,
            "warmup accounting",
        )
        warmup_values = tuple(int(value) for value in warmup_match.groups())

    total_operations = int(
        _required_match(
            r"Total Operations:\s+(\d+)", benchmark, "total operations"
        ).group(1)
    )
    qps = float(_required_match(r"QPS:\s+([0-9.]+)", benchmark, "QPS").group(1))
    get_match = _required_match(
        r"GET Operations:\s+(\d+).*?Hits:\s+(\d+).*?"
        r"Misses:\s+(\d+).*?Errors:\s+(\d+)",
        benchmark,
        "GET accounting",
    )
    set_match = _required_match(
        r"SET Operations:\s+(\d+).*?Successes:\s+(\d+).*?Errors:\s+(\d+)",
        benchmark,
        "SET accounting",
    )
    latencies = tuple(
        float(
            _required_match(
                rf"{label}:\s+([0-9.]+)", benchmark, f"{label} latency"
            ).group(1)
        )
        for label in ("P50", "P95", "P99", "P99.9")
    )
    return ClientSummary(
        warmup_operations=warmup_values[0],
        warmup_set_successes=warmup_values[1],
        warmup_set_errors=warmup_values[2],
        warmup_tail_set_errors=warmup_values[3],
        total_operations=total_operations,
        qps=qps,
        get_operations=int(get_match.group(1)),
        get_hits=int(get_match.group(2)),
        get_misses=int(get_match.group(3)),
        get_errors=int(get_match.group(4)),
        set_operations=int(set_match.group(1)),
        set_successes=int(set_match.group(2)),
        set_errors=int(set_match.group(3)),
        latencies_ms=(latencies[0], latencies[1], latencies[2], latencies[3]),
        refill_operations=sum(
            int(value)
            for value in re.findall(r"OPEN_LOOP_RESULT [^\n]*refill_set=(\d+)", stdout)
        ),
        server_population=server_population,
    )


def validate_client_summary(
    summary: ClientSummary,
    *,
    require_zero_errors: bool = False,
    require_warmup: bool = False,
) -> None:
    if summary.total_operations <= 0:
        raise ValueError("client reported no operations")
    if not math.isfinite(summary.qps) or summary.qps <= 0:
        raise ValueError("client reported an invalid QPS")
    if (
        summary.get_operations + summary.set_operations - summary.refill_operations
        != summary.total_operations
    ):
        raise ValueError("GET and SET totals do not match total operations")
    if (
        summary.get_hits + summary.get_misses + summary.get_errors
        != summary.get_operations
    ):
        raise ValueError("GET accounting is inconsistent")
    if summary.set_successes + summary.set_errors != summary.set_operations:
        raise ValueError("SET accounting is inconsistent")
    if summary.get_hits + summary.get_misses + summary.set_successes <= 0:
        raise ValueError("client reported no successful protocol responses")
    if require_zero_errors and (summary.get_errors != 0 or summary.set_errors != 0):
        raise ValueError("client reported protocol errors")
    if (
        summary.warmup_set_successes + summary.warmup_set_errors
        != summary.warmup_operations
    ):
        raise ValueError("warmup SET accounting is inconsistent")
    if (
        require_warmup
        and not summary.server_population
        and (
            summary.warmup_operations <= 0
            or summary.warmup_set_successes <= 0
            or summary.warmup_tail_set_errors != 0
        )
    ):
        raise ValueError("warmup did not finish with positive, error-free SET traffic")
    if any(not math.isfinite(value) or value < 0 for value in summary.latencies_ms):
        raise ValueError("client reported invalid latency percentiles")
    if list(summary.latencies_ms) != sorted(summary.latencies_ms):
        raise ValueError("client latency percentiles are not monotonic")


def validate_executable(path: pathlib.Path) -> None:
    if not path.is_file():
        raise FileNotFoundError(f"benchmark binary not found: {path}")
    if not os.access(path, os.X_OK):
        raise PermissionError(f"benchmark binary is not executable: {path}")


def _write_and_print_output(role: str, stdout: str) -> None:
    log_path = os.environ.get(
        "UCACHE_BENCH_LOG_PATH", os.path.join(UCACHE_BENCH_DIR, f"{role}_output.log")
    )
    try:
        with open(log_path, "w") as log_file:
            log_file.write(stdout)
        print(f"Full {role} output written to {log_path}", file=sys.stderr)
    except OSError as error:
        print(f"Warning: could not write {role} log: {error}", file=sys.stderr)

    lines = stdout.splitlines()
    if len(lines) > 200:
        print(f"[...truncated {len(lines) - 200} lines of verbose output...]")
    print("\n".join(lines[-200:]))


def profile_server() -> None:
    """Record a system-wide perf profile for 5 seconds.

    Skips if perf.data already exists.
    """
    if os.path.exists("perf.data"):
        return
    print("DCPERF_PERF_RECORD=1, starting perf record...")
    subprocess.run(
        ["perf", "record", "-a", "-g", "-o", "perf.data", "--", "sleep", "5"]
    )


def get_affinitize_nic_path() -> str:
    """Get path to the affinitize_nic script.

    Checks system path first, then common packages dir, falls back to
    benchmark-local copy (created by install script for OSS builds).
    """
    if os.path.exists(AFFINITIZE_NIC_SYSTEM_PATH):
        return AFFINITIZE_NIC_SYSTEM_PATH
    # Internal fbpkg: shared utility in packages/common/affinitize/
    common_path = os.path.join(
        BENCHPRESS_ROOT, "packages", "common", "affinitize", "affinitize_nic.py"
    )
    if os.path.exists(common_path):
        return common_path
    # OSS: copied by install script to benchmark dir
    return os.path.join(UCACHE_BENCH_DIR, "affinitize", "affinitize_nic.py")


def _clamp_to_nic_max_channels(interface_name: str, n_channels: int) -> int:
    """Query NIC max combined channels and clamp n_channels if it exceeds the limit."""
    try:
        result = subprocess.run(
            ["ethtool", "-l", interface_name],
            capture_output=True,
            text=True,
            check=True,
        )
        # Parse "Combined:" from the "Pre-set maximums" section (before "Current hardware settings")
        sections = result.stdout.split("Current hardware settings")
        if len(sections) > 1:
            for line in sections[0].split("\n"):
                if "Combined:" in line:
                    max_channels = int(line.split(":")[1].strip())
                    if n_channels > max_channels:
                        print(
                            f"Clamping n_channels from {n_channels} to NIC max {max_channels}"
                        )
                        return max_channels
                    break
    except (subprocess.CalledProcessError, OSError, ValueError) as e:
        print(f"Warning: could not query NIC max channels: {e}")
    return n_channels


def even_rss_channel_count(n_channels: int) -> int:
    """Largest power of two not exceeding the requested channel count."""
    return 1 << (n_channels.bit_length() - 1) if n_channels > 0 else 0


def parse_rss_ring_entries(output: str) -> dict[int, int]:
    entries: dict[int, int] = {}
    for line in output.splitlines():
        match = re.match(r"^\s*\d+:((?:\s+\d+)+)\s*$", line)
        if match:
            for ring in match.group(1).split():
                index = int(ring)
                entries[index] = entries.get(index, 0) + 1
    return entries


def _current_nic_channels(interface: str) -> int | None:
    try:
        result = subprocess.run(
            ["ethtool", "-l", interface], capture_output=True, text=True, check=True
        )
        sections = result.stdout.split("Current hardware settings")
        if len(sections) > 1:
            for line in sections[1].splitlines():
                if "Combined:" in line:
                    return int(line.split(":")[1].strip())
    except (subprocess.CalledProcessError, OSError, ValueError) as error:
        print(f"Warning: could not read current NIC channels: {error}")
    return None


def _report_rss_spread(interface: str, n_channels: int) -> None:
    try:
        result = subprocess.run(
            ["ethtool", "-x", interface], capture_output=True, text=True, check=True
        )
    except (subprocess.CalledProcessError, OSError) as error:
        print(f"Warning: could not read RSS indirection table: {error}")
        return
    entries = parse_rss_ring_entries(result.stdout)
    if not entries:
        print("Warning: RSS indirection table not found")
        return
    low, high = min(entries.values()), max(entries.values())
    print(
        f"RSS indirection: {sum(entries.values())} entries over {len(entries)} "
        f"rings, {low}-{high} entries per ring"
    )
    if low != high or set(entries) != set(range(n_channels)):
        print("Warning: RSS indirection table is uneven or has unexpected rings")


def affinitize_nic(args: argparse.Namespace) -> None:
    """Configure NIC IRQ affinity to distribute interrupts across CPUs.

    This prevents IRQ processing from bottlenecking on a few cores.
    Ported from TaoBench's NIC affinity tuning.

    Steps:
    1. Set the number of NIC combined channels using ethtool
    2. Redistribute IRQ affinity across CPUs using affinitize_nic.py
    """
    n_cores = len(os.sched_getaffinity(0))
    n_channels = int(n_cores * args.nic_channel_ratio)

    if n_channels <= 0:
        print(
            f"Skipping NIC affinity: n_channels={n_channels} "
            f"(cores={n_cores}, ratio={args.nic_channel_ratio})"
        )
        return

    if args.interface_name == "lo" or not args.real:
        return
    try:
        descriptor = os.open(
            NIC_SETUP_LOCK_PATH, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            n_channels = _clamp_to_nic_max_channels(args.interface_name, n_channels)
            even_channels = even_rss_channel_count(n_channels)
            if even_channels != n_channels:
                print(f"Rounding NIC channels from {n_channels} to {even_channels}")
            if even_channels > 0:
                _configure_nic(args, even_channels)
    except OSError as error:
        print(f"Warning: could not lock NIC setup: {error}")


def _configure_nic(args: argparse.Namespace, n_channels: int) -> None:
    # Step 1: Set NIC channel count
    if _current_nic_channels(args.interface_name) == n_channels:
        print(f"NIC already has {n_channels} combined channels")
    else:
        try:
            cmd = ["ethtool", "-L", args.interface_name, "combined", str(n_channels)]
            print(f"Setting NIC channels: {' '.join(cmd)}")
            subprocess.run(cmd, check=True, capture_output=True)
        except (subprocess.CalledProcessError, OSError) as e:
            print(f"Warning: failed to set NIC channels to {n_channels}: {e}")

    # Step 2: Set IRQ affinity
    try:
        cmd = [
            get_affinitize_nic_path(),
            "-f",
            "-a",
            "--xps",
            "--interface",
            args.interface_name,
        ]
        if getattr(args, "affinitize_iolocal_cores", 0):
            cpus = affinity.get_iolocal_cores(args.interface_name, n_channels)
            print(f"IO-local IRQ CPUs: {cpus}")
            cmd += ["--cpus", *(str(cpu) for cpu in cpus)]
        elif args.hard_binding:
            cmd += [
                "--cpus",
                *(str(cpu) for cpu in sorted(os.sched_getaffinity(0))[:n_channels]),
            ]
        else:
            cpus = affinity.get_irq_cores(n_channels)
            print(f"All-node IRQ CPUs: {cpus}")
            cmd += ["--cpus", *(str(cpu) for cpu in cpus)]
        print(f"Setting NIC IRQ affinity: {' '.join(cmd)}")
        subprocess.run(cmd, check=True, capture_output=True)
    except (subprocess.CalledProcessError, OSError, ValueError) as e:
        print(f"Warning: failed to set NIC IRQ affinity: {e}")

    _report_rss_spread(args.interface_name, n_channels)


def run_server(args: argparse.Namespace) -> None:  # noqa: C901
    """Run the UcacheBench server.

    Server binary flags are defined in:
    - main.cpp: port, verbose, memory_mb, hash_power, pool_name, navy_* options
               admin_port, num_clients, timeout_seconds (for multi-client coordination)
    - UcacheBenchRpcServer.cpp: rpc_io_threads, rpc_io_threads_multiplier,
      rpc_num_acceptor_threads, rpc_num_cpu_worker_threads, cpu_pinning_* options
    """
    if args.server_instances < 0:
        raise ValueError("--server-instances must be non-negative")
    if not os.environ.get("UCACHE_BENCH_SUPERVISED") and (
        args.autosize or args.server_instances > 1
    ):
        count = runtime.server_instance_count(args.server_instances)
        if count > 1:
            if args.nic_channel_ratio > 0:
                affinitize_nic(args)
            runtime.launch_servers(
                args, pathlib.Path(UCACHE_BENCH_DIR), pathlib.Path(__file__), count
            )
            return
    state_dir = pathlib.Path(os.environ.get("UCACHE_BENCH_STATE_DIR", UCACHE_BENCH_DIR))
    runtime.parse_protocol_error_rate(str(args.max_protocol_error_rate))
    runtime.validate_fixed_qps(args)
    if args.process_ramp_seconds < 0:
        raise ValueError("--process-ramp-seconds must be non-negative")
    if args.full_load_stabilization_seconds < 0:
        raise ValueError("--full-load-stabilization-seconds must be non-negative")
    if args.full_load_stabilization_seconds > 0 and args.process_ramp_seconds == 0:
        raise ValueError(
            "--full-load-stabilization-seconds requires --process-ramp-seconds"
        )

    if getattr(args, "autosize", 0):
        resolved = runtime.resolve_server(args)
        print("RUNTIME_CONFIGURATION " + json.dumps(resolved), flush=True)
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "runtime_configuration.json").write_text(
            json.dumps(resolved, indent=2)
        )

    # Calculate memory size
    memory_mb = int(args.memory_mb * MEM_USAGE_FACTOR)

    # Auto-calculate hash_power if not explicitly set
    # (default value is 20, which is too small for production workloads)
    hash_power = args.hash_power
    if args.hash_power == 20:  # Default value, likely not explicitly set
        hash_power = calculate_hash_power(memory_mb)
        print(f"Auto-calculated hash_power={hash_power} for {memory_mb}MB memory")

    # Configure NIC IRQ affinity before starting server
    if args.interface_name != "lo" and args.nic_channel_ratio > 0:
        affinitize_nic(args)

    print(
        f"Starting UcacheBench server with {args.memory_mb}MB memory on port {args.port}"
    )

    server_binary = os.path.join(UCACHE_BENCH_DIR, "server", "ucachebench_server")
    server_cmd = [server_binary]
    if getattr(args, "server_numa_interleave", 0) > 0:
        numactl = shutil.which("numactl")
        if numactl is None:
            raise RuntimeError(
                "--server-numa-interleave requires numactl on the server host"
            )
        server_cmd = [numactl, "--interleave=all", server_binary]
    server_cmd.extend(
        [
            f"--port={args.port}",
            f"--memory_mb={args.memory_mb}",
            f"--hash_power={hash_power}",
            f"--pool_name={args.pool_name}",
        ]
    )

    # Add DRAM tuning parameters if provided
    if args.lru_rebalance_interval_sec is not None:
        server_cmd.append(
            f"--lru_rebalance_interval_sec={args.lru_rebalance_interval_sec}"
        )
    if args.lru_rebalancing_hits_min_age_sec is not None:
        server_cmd.append(
            f"--lru_rebalancing_hits_min_age_sec={args.lru_rebalancing_hits_min_age_sec}"
        )
    if args.lru_rebalancing_hits_max_age_sec is not None:
        server_cmd.append(
            f"--lru_rebalancing_hits_max_age_sec={args.lru_rebalancing_hits_max_age_sec}"
        )
    if args.lru_hits_victim_by_free_mem:
        server_cmd.append("--lru_hits_victim_by_free_mem=true")
    if args.hashtable_lock_power is not None:
        server_cmd.append(f"--hashtable_lock_power={args.hashtable_lock_power}")
    if args.cachelib_num_shards is not None:
        server_cmd.append(f"--cachelib_num_shards={args.cachelib_num_shards}")
    if args.min_alloc_size is not None:
        server_cmd.append(f"--min_alloc_size={args.min_alloc_size}")

    # Admin server configuration for multi-client coordination
    # Pass admin_port to server if explicitly set (>0) or if num_clients > 0
    # The server binary handles -1 as auto-default (port+1 when num_clients > 0)
    if args.admin_port > 0:
        server_cmd.append(f"--admin_port={args.admin_port}")
    if args.num_clients > 0:
        server_cmd.append(f"--num_clients={args.num_clients}")
    if args.timeout_seconds != 600:
        server_cmd.append(f"--timeout_seconds={args.timeout_seconds}")
    if args.process_ramp_seconds > 0:
        if args.num_clients <= 0:
            raise ValueError("--process-ramp-seconds requires --num-clients")
        server_cmd.append(f"--process_ramp_seconds={args.process_ramp_seconds}")
    if args.full_load_stabilization_seconds > 0:
        server_cmd.append(
            f"--full_load_stabilization_seconds={args.full_load_stabilization_seconds}"
        )

    # RPC configuration
    if args.rpc_io_threads > 0:
        server_cmd.append(f"--rpc_io_threads={args.rpc_io_threads}")
    if args.rpc_io_threads_multiplier != 1.0:
        server_cmd.append(
            f"--rpc_io_threads_multiplier={args.rpc_io_threads_multiplier}"
        )
    if args.rpc_num_acceptor_threads != 4:
        server_cmd.append(f"--rpc_num_acceptor_threads={args.rpc_num_acceptor_threads}")
    if args.rpc_num_cpu_worker_threads != 1:
        server_cmd.append(
            f"--rpc_num_cpu_worker_threads={args.rpc_num_cpu_worker_threads}"
        )
    if args.rpc_socket_max_reads_per_event != 1:
        server_cmd.append(
            f"--rpc_socket_max_reads_per_event={args.rpc_socket_max_reads_per_event}"
        )

    # CPU pinning configuration
    if args.cpu_pinning_enabled:
        server_cmd.append("--cpu_pinning_enabled=true")
        if not args.cpu_pinning_avoid_irqs:
            server_cmd.append("--cpu_pinning_avoid_irqs=false")
        if args.cpu_pinning_network_interface != "eth0":
            server_cmd.append(
                f"--cpu_pinning_network_interface={args.cpu_pinning_network_interface}"
            )
        if args.cpu_pinning_physical_cores_only:
            server_cmd.append("--cpu_pinning_physical_cores_only=true")
        if args.cpu_pinning_exclusive:
            server_cmd.append("--cpu_pinning_exclusive=true")
        if not args.cpu_pinning_reduce_threads:
            server_cmd.append("--cpu_pinning_reduce_threads=false")

    # Navy (hybrid mode) configuration
    if args.navy_cache_size_mb > 0:
        server_cmd.extend(
            [
                f"--navy_cache_path={args.navy_cache_path}",
                f"--navy_cache_size_mb={args.navy_cache_size_mb}",
                f"--navy_block_size={args.navy_block_size}",
                f"--navy_device_max_write_rate={args.navy_device_max_write_rate}",
                f"--navy_region_size_mb={args.navy_region_size_mb}",
                f"--navy_clean_regions_pool={args.navy_clean_regions_pool}",
                f"--navy_truncate_file={'true' if args.navy_truncate_file else 'false'}",
            ]
        )

    if args.verbose:
        server_cmd.append("--verbose=true")

    # Fiber configuration
    if args.enable_fibers:
        server_cmd.append("--enable_fibers=true")
    if args.fiber_stack_size != 65536:
        server_cmd.append(f"--fiber_stack_size={args.fiber_stack_size}")
    if args.fiber_max_pool_size != 1000:
        server_cmd.append(f"--fiber_max_pool_size={args.fiber_max_pool_size}")
    if args.fiber_pool_resize_period_ms != 1000:
        server_cmd.append(
            f"--fiber_pool_resize_period_ms={args.fiber_pool_resize_period_ms}"
        )

    # Per-request CPU overhead simulation
    if args.cpu_overhead_level > 0:
        server_cmd.append(f"--cpu_overhead_level={args.cpu_overhead_level}")

    # CacheTable-style bucket locking
    if args.bucket_lock_power > 0:
        server_cmd.append(f"--bucket_lock_power={args.bucket_lock_power}")

    # Configurable per-request CPU work. Always forward these, including 0:
    # omitting the flag lets the server fall back to its own gflag default, so
    # requesting 0 would silently enable whatever that default happens to be.
    server_cmd.append(f"--cpu_work_us={args.cpu_work_us}")
    io_latency_us = int(getattr(args, "io_latency_us", 0) or 0)
    server_cmd.append(f"--io_latency_us={io_latency_us}")

    # Dictionary ZSTD reply compression
    server_cmd.append(f"--zstd_compress_pct={args.zstd_compress_pct}")
    server_cmd.append(f"--zstd_level={args.zstd_level}")
    server_cmd.append(f"--zstd_dict_size={args.zstd_dict_size}")

    # MM2Q (LRU container) settings
    server_cmd.append(f"--mm_lru_refresh_time={args.mm_lru_refresh_time}")
    server_cmd.append(f"--mm_lru_refresh_ratio={args.mm_lru_refresh_ratio}")
    server_cmd.append(
        f"--mm_try_lock_update={str(bool(args.mm_try_lock_update)).lower()}"
    )
    server_cmd.append(
        f"--mm_update_on_read={str(bool(args.mm_update_on_read)).lower()}"
    )
    server_cmd.append(
        f"--mm_update_on_write={str(bool(args.mm_update_on_write)).lower()}"
    )

    # Production-like per-request features
    if args.production_features:
        server_cmd.append("--production_features=true")

    if getattr(args, "autosize", 0):
        server_cmd.append(f"--runtime_client_plan={args.runtime_client_plan}")
        server_cmd.extend(
            [
                f"--calibration_host_cpu={'true' if args.cpu_criterion == 'host' else 'false'}",
                f"--calibration_cpu_count={args.calibration_cpu_count}",
                f"--cpu_acceptance_target_cpu={args.cpu_acceptance_min}",
                f"--cpu_acceptance_max_cpu={args.cpu_acceptance_max}",
                f"--cpu_acceptance_required={'true' if args.auto_calibrate else 'false'}",
            ]
        )
        if args.auto_calibrate:
            server_cmd.extend(
                [
                    f"--calibration_target_cpu={args.target_cpu}",
                    f"--calibration_initial_qps={args.calibration_initial_qps}",
                    f"--calibration_interval_seconds={args.calibration_interval_seconds}",
                    f"--calibration_max_steps={args.calibration_max_steps}",
                    f"--max_protocol_error_rate={args.max_protocol_error_rate}",
                ]
            )

    t_prof = None
    if "DCPERF_PERF_RECORD" in os.environ and os.environ["DCPERF_PERF_RECORD"] == "1":
        delay = args.perf_record_delay
        print(f"DCPERF_PERF_RECORD=1, will start perf record after {delay}s delay")
        t_prof = threading.Timer(delay, profile_server)

    server_cmd.append(
        f"--measurement_coordinator_port={args.measurement_coordinator_port}"
    )
    instructions_stop = threading.Event()
    instructions_thread = None
    control_process = None
    control_log = None
    if args.server_warmup:
        if not 0 < args.control_plane_port <= 65535:
            raise ValueError("Invalid control-plane port")
        server_cmd.extend(
            [
                f"--control_plane_port={args.control_plane_port}",
                f"--distribution_config={args.distribution_config}",
                f"--population_workers={args.population_workers}",
                f"--population_fill_fraction={args.population_fill_fraction}",
            ]
        )
        if args.real and not args.control_plane_external:
            control_log = (state_dir / "control_plane.log").open("w")
            control_process = subprocess.Popen(
                [
                    os.path.join(UCACHE_BENCH_DIR, "server", "ucachebench_server"),
                    "--control_plane_only=true",
                    f"--control_plane_port={args.control_plane_port}",
                    f"--control_plane_servers={args.control_plane_servers}",
                    f"--control_server_hostname={socket.getfqdn()}",
                    f"--distribution_config={args.distribution_config}",
                ],
                stdout=control_log,
                stderr=subprocess.STDOUT,
            )
            try:
                runtime.wait_for_control_plane(args.control_plane_port, control_process)
            except (OSError, RuntimeError):
                control_process.terminate()
                control_process.wait()
                control_log.close()
                raise
    if (
        getattr(args, "autosize", 0)
        and args.real
        and not os.environ.get("UCACHE_BENCH_SUPERVISED")
    ):
        instructions_thread = threading.Thread(
            target=runtime.publish_when_ready,
            args=(args, state_dir, instructions_stop),
        )
        instructions_thread.start()
    try:
        if t_prof is not None:
            t_prof.start()
        result = run_cmd(server_cmd, timeout=None, for_real=args.real)
    finally:
        if t_prof is not None:
            t_prof.cancel()
        instructions_stop.set()
        if instructions_thread is not None:
            instructions_thread.join()
        if control_process is not None:
            control_process.terminate()
            try:
                control_process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                control_process.kill()
                control_process.wait()
        if control_log is not None:
            control_log.close()
    _write_and_print_output("server", result.stdout)

    shutdown_warning = False
    if args.real:
        outcome = runtime.server_measurement_result(
            result.stdout, result.returncode, args.duration_seconds, args.num_clients
        )
        runtime.write_measurement_artifacts(state_dir, outcome)
        print("SERVER_MEASUREMENT_RESULT " + json.dumps(outcome), flush=True)
        if (
            outcome["shutdown"]["warning"]
            and outcome["cpu_acceptance_passed"]
            and not result.timed_out
        ):
            print(
                f"Warning: server shutdown exited {result.returncode} after complete "
                "measurement; client accounting and measurement gates still apply",
                file=sys.stderr,
                flush=True,
            )
            shutdown_warning = True

    if not shutdown_warning:
        result.check()


def run_client(args: argparse.Namespace) -> None:  # noqa: C901
    """Run the UcacheBench client.

    Client binary flags are defined in UcacheBenchClient.cpp.
    """
    if getattr(args, "autosize_client", 0):
        if not args.real:
            raise ValueError("--autosize-client requires --real")
        if args.nic_channel_ratio > 0:
            affinitize_nic(args)
        runtime.launch_clients(
            args, pathlib.Path(UCACHE_BENCH_DIR), pathlib.Path(__file__)
        )
        return
    if args.nic_channel_ratio > 0:
        affinitize_nic(args)
    print(
        f"Starting UcacheBench client connecting to {args.server_host}:{args.server_port}"
    )

    client_binary = os.path.join(UCACHE_BENCH_DIR, "client", "ucachebench_client")
    client_cmd = [
        client_binary,
        f"--server_host={args.server_host}",
        f"--server_port={args.server_port}",
        f"--duration_seconds={args.duration_seconds}",
        f"--warmup_seconds={args.warmup_seconds}",
        f"--key_count={args.key_count}",
        f"--value_size_min={args.value_size_min}",
        f"--value_size_max={args.value_size_max}",
        f"--get_ratio={args.get_ratio}",
        f"--num_proxies={args.num_proxies}",
        f"--num_threads={args.num_threads}",
        f"--max_inflight={args.max_inflight}",
        f"--additional_fanout={args.additional_fanout}",
    ]
    if args.control_server_port > 0:
        client_cmd.append(f"--control_server_port={args.control_server_port}")
    if args.control_plane_port > 0:
        client_cmd.extend(
            [
                f"--control_plane_host={args.control_plane_host or args.server_host}",
                f"--control_plane_port={args.control_plane_port}",
                f"--target_hit_ratio={args.target_hit_ratio}",
            ]
        )

    lane_stagger = getattr(args, "lane_phase_stagger_us", 0)
    open_loop_qps = getattr(args, "open_loop_qps", 0)
    process_ramp_seconds = getattr(args, "process_ramp_seconds", 0)
    if process_ramp_seconds < 0:
        raise ValueError("--process-ramp-seconds must be non-negative")
    if process_ramp_seconds > 0 and args.admin_port <= 0:
        raise ValueError("--process-ramp-seconds requires --admin-port")
    if process_ramp_seconds > 0 and open_loop_qps <= 0:
        raise ValueError("--process-ramp-seconds requires --open-loop-qps")
    if process_ramp_seconds > 0 and args.auto_concurrency:
        raise ValueError(
            "--process-ramp-seconds and --auto-concurrency are mutually exclusive"
        )
    if open_loop_qps < 0:
        raise ValueError("--open-loop-qps must be non-negative")
    if getattr(args, "open_loop_max_outstanding", 256) <= 0:
        raise ValueError("--open-loop-max-outstanding must be positive")
    if getattr(args, "open_loop_max_lateness_us", 1000) <= 0:
        raise ValueError("--open-loop-max-lateness-us must be positive")
    if open_loop_qps > 0 and lane_stagger > 0:
        raise ValueError(
            "--open-loop-qps and --lane-phase-stagger-us are mutually exclusive"
        )
    if open_loop_qps > 0 and args.auto_concurrency:
        raise ValueError(
            "--open-loop-qps and --auto-concurrency are mutually exclusive"
        )
    if open_loop_qps > 0 and getattr(args, "open_loop_max_lateness_us", 1000) == 0:
        raise ValueError("--open-loop-max-lateness-us must be positive")
    if lane_stagger > 0:
        client_cmd.append(f"--lane_phase_stagger_us={lane_stagger}")

    if open_loop_qps > 0:
        client_cmd.extend(
            [
                f"--open_loop_qps={open_loop_qps}",
                f"--open_loop_max_outstanding={getattr(args, 'open_loop_max_outstanding', 256)}",
                f"--open_loop_max_lateness_us={getattr(args, 'open_loop_max_lateness_us', 1000)}",
                f"--open_loop_refill_on_miss={'true' if getattr(args, 'open_loop_refill_on_miss', 0) else 'false'}",
            ]
        )

    warmup_max_inflight = getattr(args, "warmup_max_inflight", 0)
    disable_warmup_adaptive = not bool(getattr(args, "warmup_adaptive_load", 1))
    if warmup_max_inflight > 0:
        client_cmd.append(f"--warmup_max_inflight={warmup_max_inflight}")
    elif args.max_inflight <= 5:
        client_cmd.append("--warmup_max_inflight=50")
        disable_warmup_adaptive = True

    # Admin server coordination (uses server_host since admin runs on same machine)
    if args.admin_port > 0:
        client_cmd.append(f"--admin_port={args.admin_port}")
    if process_ramp_seconds > 0:
        client_cmd.append(f"--process_ramp_seconds={process_ramp_seconds}")

    # Connection ramp-up configuration
    if args.connection_ramp_seconds != 10:
        client_cmd.append(f"--connection_ramp_seconds={args.connection_ramp_seconds}")
    if disable_warmup_adaptive:
        client_cmd.append("--warmup_adaptive_load=false")
    if args.warmup_initial_inflight != 2:
        client_cmd.append(f"--warmup_initial_inflight={args.warmup_initial_inflight}")

    # Timeout configuration
    if args.connection_timeout_ms != 5000:
        client_cmd.append(f"--connection_timeout_ms={args.connection_timeout_ms}")
    if args.send_timeout_ms != 5000:
        client_cmd.append(f"--send_timeout_ms={args.send_timeout_ms}")

    # Security configuration
    if args.security_mech != "plain":
        client_cmd.append(f"--security_mech={args.security_mech}")

    # Distribution configuration
    if args.use_distribution:
        client_cmd.append("--use_distribution=true")
        if args.distribution_config:
            client_cmd.append(f"--distribution_config={args.distribution_config}")

    # Zipfian distribution configuration
    if args.zipfian:
        client_cmd.append("--zipfian=true")
        if args.zipfian_skew != 0.99:
            client_cmd.append(f"--zipfian_skew={args.zipfian_skew}")
    if args.hot_key_ratio > 0.0:
        client_cmd.append(f"--hot_key_ratio={args.hot_key_ratio}")

    # Random source IP for fanout
    if args.enable_random_source_ip:
        client_cmd.append("--enable_random_source_ip=true")

    if args.failures_until_tko > 0:
        client_cmd.append(f"--failures_until_tko={args.failures_until_tko}")

    if open_loop_qps > 0:
        client_cmd.append("--use_same_thread_client=true")
    elif not args.use_same_thread_client:
        client_cmd.append("--use_same_thread_client=false")

    # Simplified connection control
    if args.num_connections > 0:
        client_cmd.append(f"--num_connections={args.num_connections}")

    # Auto-concurrency discovery
    if args.auto_concurrency:
        client_cmd.append("--auto_concurrency=true")
        if args.ramp_seconds != 30:
            client_cmd.append(f"--ramp_seconds={args.ramp_seconds}")
        if args.target_utilization != 1.0:
            client_cmd.append(f"--target_utilization={args.target_utilization}")

    if args.verbose:
        client_cmd.append("--verbose=true")

    result = run_cmd(client_cmd, timeout=None, for_real=args.real)
    _write_and_print_output("client", result.stdout)
    result.check()
    if args.real:
        validate_client_summary(parse_client_summary(result.stdout))


def init_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        description="UcacheBench benchmark runner",
    )

    # Sub-command parsers
    sub_parsers = parser.add_subparsers(dest="command", required=True, help="Commands")
    server_parser = sub_parsers.add_parser(
        "server",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        help="Run UcacheBench server",
    )
    client_parser = sub_parsers.add_parser(
        "client",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        help="Run UcacheBench client",
    )
    server_parser.add_argument("--server-warmup", type=int, choices=[0, 1], default=0)
    server_parser.add_argument(
        "--server-instances",
        type=int,
        default=0,
        help="Server instances (0 = one per 128 physical cores or CPU NUMA node)",
    )
    server_parser.add_argument(
        "--measurement-coordinator-port", type=int, default=0, help=argparse.SUPPRESS
    )
    server_parser.add_argument("--control-plane-port", type=int, default=12211)
    server_parser.add_argument("--control-plane-servers", type=int, default=1)
    server_parser.add_argument(
        "--control-plane-external", type=int, choices=[0, 1], default=0
    )
    server_parser.add_argument("--population-workers", type=int, default=16)
    server_parser.add_argument("--population-fill-fraction", type=float, default=0.99)
    client_parser.add_argument("--control-server-port", type=int, default=0)
    client_parser.add_argument("--control-plane-host", default="")
    client_parser.add_argument("--control-plane-port", type=int, default=0)
    client_parser.add_argument("--target-hit-ratio", type=float, default=0.84)

    # =========================================================================
    # Server arguments (aligned with main.cpp and UcacheBenchRpcServer.cpp)
    # =========================================================================

    server_parser.add_argument(
        "--autosize",
        type=int,
        default=0,
        help="Resolve zero resource placeholders and generate client commands",
    )
    server_parser.add_argument(
        "--variant", choices=["production", "extreme"], default="production"
    )
    server_parser.add_argument(
        "--num-client-hosts",
        type=int,
        default=0,
        help="Client hosts (0 = autosize: one for production)",
    )
    server_parser.add_argument(
        "--client-processes",
        type=int,
        default=0,
        help="Total client processes (0 = auto)",
    )
    server_parser.add_argument(
        "--client-proxies",
        type=int,
        default=0,
        help="Proxy threads per process (0 = auto)",
    )
    server_parser.add_argument("--total-connections", type=int, default=0)
    server_parser.add_argument("--key-count", type=int, default=0)
    server_parser.add_argument(
        "--target-hit-ratio",
        type=float,
        default=0.84,
        help="GET hits / (hits + misses) used to estimate the autosized key range",
    )
    server_parser.add_argument(
        "--distribution-config",
        default="./packages/ucache_bench/traffic_dist.json",
        help="Client traffic profile used for workload generation and key sizing",
    )
    server_parser.add_argument(
        "--aggregate-qps",
        type=int,
        default=0,
        help="Initial logical arrival QPS (0 = auto seed)",
    )
    server_parser.add_argument(
        "--fixed-qps",
        type=int,
        default=0,
        help="Fixed aggregate logical arrival QPS across all clients; "
        "disables calibration and CPU acceptance (requires --autosize=1)",
    )
    server_parser.add_argument("--auto-calibrate", type=int, choices=[0, 1], default=1)
    server_parser.add_argument(
        "--max-protocol-error-rate",
        type=runtime.parse_protocol_error_rate,
        default=runtime.DEFAULT_MAX_PROTOCOL_ERROR_RATE,
        help="Maximum total error fraction of attempted arrivals (0 = zero errors)",
    )
    server_parser.add_argument(
        "--target-cpu",
        type=float,
        default=0,
        help="CPU fraction in the selected scope; 0 selects mode target",
    )
    server_parser.add_argument(
        "--cpu-criterion", choices=["process", "host"], default="process"
    )
    server_parser.add_argument(
        "--cpu-acceptance-min",
        type=float,
        default=0,
        help="Measurement CPU lower bound; 0 uses target-cpu minus 0.005",
    )
    server_parser.add_argument(
        "--cpu-acceptance-max",
        type=float,
        default=0,
        help="Measurement CPU upper bound; 0 uses target-cpu plus 0.025",
    )
    server_parser.add_argument("--calibration-interval-seconds", type=int, default=60)
    server_parser.add_argument("--calibration-max-steps", type=int, default=10)
    server_parser.add_argument("--refill-on-miss", type=int, default=0)
    server_parser.add_argument(
        "--key-range-factor",
        type=float,
        default=runtime.sizing.DEFAULT_KEY_RANGE_FACTOR,
    )
    server_parser.add_argument("--warmup-seconds", type=int, default=3600)
    server_parser.add_argument("--duration-seconds", type=int, default=240)
    client_parser.add_argument("--nic-channel-ratio", type=float, default=1.0)
    client_parser.add_argument("--interface-name", default="eth0")
    client_parser.add_argument("--hard-binding", type=int, default=0)
    client_parser.add_argument("--affinitize-iolocal-cores", type=int, default=0)
    client_parser.add_argument("--client-cpu-affinity", type=int, default=1)
    client_parser.add_argument(
        "--autosize-client",
        type=int,
        default=0,
        help="Fetch server plan and launch all client processes for this host",
    )

    # Basic server configuration
    server_parser.add_argument(
        "--port", type=int, default=11212, help="Port to listen on"
    )
    server_parser.add_argument(
        "--memory-mb",
        type=int,
        default=1024,
        help="Memory size in MB for DRAM cache",
    )
    server_parser.add_argument(
        "--server-numa-interleave",
        type=int,
        default=-1,
        choices=(-1, 0, 1),
        help="NUMA interleave (-1 = autosize by memory nodes, 0 = off, 1 = on)",
    )
    server_parser.add_argument(
        "--hash-power",
        type=int,
        default=20,
        help="Hash table power for cachelib",
    )
    server_parser.add_argument(
        "--pool-name",
        type=str,
        default="default",
        help="Pool name for cachelib",
    )
    # DRAM tuning parameters (production-like settings)
    server_parser.add_argument(
        "--lru-rebalance-interval-sec",
        type=int,
        default=None,
        help="LRU rebalance interval in seconds (None = use default/disabled)",
    )
    server_parser.add_argument(
        "--lru-rebalancing-hits-min-age-sec",
        type=int,
        default=None,
        help="Minimum LRU tail age in seconds to reduce slabs",
    )
    server_parser.add_argument(
        "--lru-rebalancing-hits-max-age-sec",
        type=int,
        default=None,
        help="Maximum LRU tail age in seconds to increase slabs",
    )
    server_parser.add_argument(
        "--lru-hits-victim-by-free-mem",
        type=int,
        default=0,
        help="Use free memory for LRU rebalancing victim selection (set to non-zero to enable)",
    )
    server_parser.add_argument(
        "--hashtable-lock-power",
        type=int,
        default=None,
        help="Hash table lock power (number of locks = 2^lock_power)",
    )
    server_parser.add_argument(
        "--cachelib-num-shards",
        type=int,
        default=None,
        help="Number of CacheLib shards (None = use default)",
    )
    server_parser.add_argument(
        "--min-alloc-size",
        type=int,
        default=None,
        help="Minimum allocation size in bytes",
    )

    # RPC configuration (from UcacheBenchRpcServer.cpp)
    server_parser.add_argument(
        "--rpc-io-threads",
        type=int,
        default=0,
        help="Number of IO threads for RPC server (0 = auto-detect)",
    )
    server_parser.add_argument(
        "--rpc-io-threads-multiplier",
        type=float,
        default=1.0,
        help="Multiplier for IO thread count (production typically uses 0.75-1.0)",
    )
    server_parser.add_argument(
        "--rpc-num-acceptor-threads",
        type=int,
        default=4,
        help="Number of acceptor threads for handling new connections",
    )
    server_parser.add_argument(
        "--rpc-num-cpu-worker-threads",
        type=int,
        default=1,
        help="Number of CPU worker threads for ThriftServer",
    )
    server_parser.add_argument(
        "--rpc-socket-max-reads-per-event",
        type=int,
        default=1,
        help="Max reads per socket per event loop iteration (production uses 1, ThriftServer default is 16)",
    )

    # CPU pinning configuration
    server_parser.add_argument(
        "--cpu-pinning-enabled",
        type=int,
        default=0,
        help="Enable CPU pinning for IO threads to reduce softirq overhead (set to non-zero to enable)",
    )
    server_parser.add_argument(
        "--cpu-pinning-avoid-irqs",
        type=int,
        default=1,
        help="Avoid CPUs that handle NIC IRQs (set to non-zero to enable)",
    )
    server_parser.add_argument(
        "--cpu-pinning-network-interface",
        type=str,
        default="eth0",
        help="Network interface name for IRQ detection",
    )
    server_parser.add_argument(
        "--cpu-pinning-physical-cores-only",
        type=int,
        default=0,
        help="Use only physical cores (skip hyperthreads) (set to non-zero to enable)",
    )
    server_parser.add_argument(
        "--cpu-pinning-exclusive",
        type=int,
        default=0,
        help="Pin each thread to exactly one CPU (exclusive mode) (set to non-zero to enable)",
    )
    server_parser.add_argument(
        "--cpu-pinning-reduce-threads",
        type=int,
        default=1,
        help="Reduce IO thread count to match non-IRQ CPU count (set to non-zero to enable)",
    )

    # NIC IRQ affinity configuration (ported from TaoBench)
    server_parser.add_argument(
        "--nic-channel-ratio",
        type=float,
        default=0.0,
        help="Ratio of NIC channels to logical cores (0.0 = disabled, 0.5 = TaoBench default). "
        "Sets ethtool combined channels and redistributes IRQ affinity.",
    )
    server_parser.add_argument(
        "--interface-name",
        type=str,
        default="eth0",
        help="Network interface name for NIC IRQ affinity tuning",
    )
    server_parser.add_argument(
        "--hard-binding",
        type=int,
        default=0,
        help="Hard bind NIC channels to specific CPU cores (set to non-zero to enable)",
    )
    server_parser.add_argument(
        "--affinitize-iolocal-cores",
        type=int,
        default=0,
        help="Select NIC IRQ CPUs from the IO-local NUMA node, balanced across L3 groups",
    )

    # Navy (hybrid mode) configuration
    server_parser.add_argument(
        "--navy-cache-path",
        type=str,
        default="/tmp/ucachebench_ssd",
        help="Path for Navy cache files",
    )
    server_parser.add_argument(
        "--navy-cache-size-mb",
        type=int,
        default=0,
        help="Navy cache size in MB (0 = DRAM-only, >0 = hybrid mode)",
    )
    server_parser.add_argument(
        "--navy-block-size",
        type=int,
        default=4096,
        help="Navy block size in bytes",
    )
    server_parser.add_argument(
        "--navy-device-max-write-rate",
        type=int,
        default=0,
        help="Max Navy write rate MB/s (0 = unlimited)",
    )
    server_parser.add_argument(
        "--navy-region-size-mb",
        type=int,
        default=16,
        help="Navy region size in MB",
    )
    server_parser.add_argument(
        "--navy-clean-regions-pool",
        type=int,
        default=4,
        help="Number of clean regions to maintain",
    )
    server_parser.add_argument(
        "--navy-truncate-file",
        type=int,
        default=1,
        help="Truncate Navy cache file on startup (set to non-zero to enable)",
    )

    # Admin server for multi-client coordination
    server_parser.add_argument(
        "--admin-port",
        type=int,
        default=-1,
        help="Admin port for multi-client coordination (-1 = auto port+1 when num_clients > 0, 0 = disabled)",
    )
    server_parser.add_argument(
        "--num-clients",
        type=int,
        default=0,
        help="Number of clients expected to connect (enables admin server when > 0)",
    )
    server_parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=600,
        help="Timeout in seconds for waiting for clients (0 = no timeout)",
    )
    server_parser.add_argument(
        "--process-ramp-seconds",
        type=int,
        default=0,
        help="Spread coordinated client-process starts over this many seconds",
    )
    server_parser.add_argument(
        "--full-load-stabilization-seconds",
        type=int,
        default=0,
        help="Delay measurement after all ramped processes reach full load",
    )

    # Fiber configuration
    server_parser.add_argument(
        "--enable-fibers",
        type=int,
        default=0,
        help="Enable fiber-based request processing (set to non-zero to enable)",
    )
    server_parser.add_argument(
        "--fiber-stack-size",
        type=int,
        default=65536,
        help="Stack size for IO thread fibers in bytes",
    )
    server_parser.add_argument(
        "--fiber-max-pool-size",
        type=int,
        default=1000,
        help="Maximum number of preallocated free fibers to keep around",
    )
    server_parser.add_argument(
        "--fiber-pool-resize-period-ms",
        type=int,
        default=1000,
        help="Period in ms for resizing the fiber pool (0 = disabled)",
    )

    # Per-request CPU overhead simulation
    server_parser.add_argument(
        "--cpu-overhead-level",
        type=int,
        default=0,
        help="Per-request CPU overhead simulation level (0=disabled, 1=light ~3%%, 2=medium ~5%%, 3=heavy ~8%%)",
    )

    # Configurable per-request CPU work
    server_parser.add_argument(
        "--cpu-work-us",
        type=int,
        default=0,
        help="Microseconds of CPU busy-work per request. 0=disabled.",
    )

    # Dictionary ZSTD reply compression
    server_parser.add_argument(
        "--zstd-compress-pct",
        type=int,
        default=0,
        help="Percent of cache hits whose value is compressed. 0=disabled.",
    )
    server_parser.add_argument(
        "--zstd-level", type=int, default=1, help="ZSTD compression level."
    )
    server_parser.add_argument(
        "--zstd-dict-size",
        type=int,
        default=65536,
        help="Size in bytes of the synthesized ZSTD dictionary.",
    )

    # MM2Q (LRU container) settings
    server_parser.add_argument(
        "--mm-lru-refresh-time",
        type=int,
        default=60,
        help="Seconds before a hit re-attempts an LRU promotion. Cachelib default is 60.",
    )
    server_parser.add_argument(
        "--mm-lru-refresh-ratio",
        type=float,
        default=0.0,
        help="Derive LRU refresh time from tail age instead of --mm-lru-refresh-time. 0=disabled.",
    )
    server_parser.add_argument(
        "--mm-try-lock-update",
        type=int,
        default=1,
        help="Best-effort LRU promotion: skip the update when the MM mutex is contended.",
    )
    server_parser.add_argument(
        "--mm-update-on-read",
        type=int,
        default=1,
        help="Promote in the MM container on reads.",
    )
    server_parser.add_argument(
        "--mm-update-on-write",
        type=int,
        default=0,
        help="Promote in the MM container on writes.",
    )

    # CacheTable-style bucket locking
    server_parser.add_argument(
        "--bucket-lock-power",
        type=int,
        default=0,
        help="CacheTable-style fiber-aware RW bucket locks. 2^N locks. Production=20. 0=disabled.",
    )

    # Production-like per-request features
    server_parser.add_argument(
        "--production-features",
        type=int,
        default=0,
        help="Enable production-like per-request overhead (key construction, ACL, stats, timestamps). 0=disabled, 1=enabled.",
    )

    # Profiling configuration
    server_parser.add_argument(
        "--perf-record-delay",
        type=int,
        default=120,
        help="Delay in seconds before starting perf record (when DCPERF_PERF_RECORD=1). "
        "Should account for client startup and warmup time.",
    )

    server_parser.add_argument(
        "--verbose",
        type=int,
        default=0,
        help="Enable verbose logging (set to non-zero to enable)",
    )
    server_parser.add_argument(
        "--real", action="store_true", help="Actually run the command"
    )
    server_parser.add_argument(
        "--io-latency-us",
        "--io_latency_us",
        dest="io_latency_us",
        type=int,
        default=0,
        help="Simulate I/O by yielding fiber per request (0 = disabled)",
    )

    # =========================================================================
    # Client arguments (aligned with UcacheBenchClient.cpp)
    # =========================================================================

    # Connection configuration
    client_parser.add_argument(
        "--server-host",
        type=str,
        required=True,
        help="Server hostname",
    )
    client_parser.add_argument(
        "--server-port",
        type=int,
        default=11211,
        help="Server port",
    )
    client_parser.add_argument(
        "--connection-timeout-ms",
        type=int,
        default=5000,
        help="Connection timeout in milliseconds",
    )
    client_parser.add_argument(
        "--send-timeout-ms",
        type=int,
        default=5000,
        help="Send timeout in milliseconds",
    )
    client_parser.add_argument(
        "--security-mech",
        type=str,
        default="plain",
        help="Security mechanism for mcrouter (plain, tls_to_plain, fizz, etc.)",
    )

    # Benchmark duration
    client_parser.add_argument(
        "--duration-seconds",
        type=int,
        default=60,
        help="Test duration in seconds",
    )
    client_parser.add_argument(
        "--warmup-seconds",
        type=int,
        default=10,
        help="Warmup duration in seconds",
    )

    # Thread and connection configuration
    client_parser.add_argument(
        "--num-proxies",
        type=int,
        default=0,
        help="Number of mcrouter proxy threads (0 = auto-detect)",
    )
    client_parser.add_argument(
        "--num-threads",
        type=int,
        default=0,
        help="Number of client worker threads for request generation (0 = auto-detect)",
    )
    client_parser.add_argument(
        "--lane-phase-stagger-us",
        type=int,
        default=0,
        help="Spread each measurement lane's first request over this many us "
        "(0 = off), to stop completion-driven lanes staying phase-locked.",
    )
    client_parser.add_argument(
        "--open-loop-qps",
        type=int,
        default=0,
        help="Logical arrival QPS per process; refill SETs add wire RPCs (0 = completion-driven)",
    )
    client_parser.add_argument(
        "--open-loop-refill-on-miss",
        type=int,
        default=0,
        help="Issue unpaced refill SETs after open-loop GET misses (1=enabled)",
    )
    client_parser.add_argument(
        "--open-loop-max-outstanding",
        type=int,
        default=256,
        help="Per-proxy outstanding safety cap for open-loop mode",
    )
    client_parser.add_argument(
        "--open-loop-max-lateness-us",
        type=int,
        default=1000,
        help="Drop open-loop arrivals later than this threshold",
    )

    client_parser.add_argument(
        "--max-inflight",
        type=int,
        default=1,
        help="Maximum number of concurrent in-flight requests",
    )
    client_parser.add_argument(
        "--additional-fanout",
        type=int,
        default=0,
        help="Number of additional connections per server for fanout",
    )
    client_parser.add_argument(
        "--num-connections",
        type=int,
        default=0,
        help="Target TCP connection count (derives num_proxies/additional_fanout automatically)",
    )
    client_parser.add_argument(
        "--auto-concurrency",
        type=int,
        default=0,
        help="Enable AIMD auto-concurrency discovery during benchmark (1=enabled, 0=disabled)",
    )
    client_parser.add_argument(
        "--ramp-seconds",
        type=int,
        default=30,
        help="Duration of AIMD ramp phase when auto-concurrency is enabled",
    )
    client_parser.add_argument(
        "--target-utilization",
        type=float,
        default=1.0,
        help="Fraction of peak concurrency for steady state (0.0-1.0)",
    )
    client_parser.add_argument(
        "--enable-random-source-ip",
        type=int,
        default=0,
        help="Enable random source IP addresses for connection fanout (set to non-zero to enable)",
    )
    client_parser.add_argument(
        "--connection-ramp-seconds",
        type=int,
        default=10,
        help="Seconds to gradually ramp up connections before warmup (0 = disabled)",
    )
    client_parser.add_argument(
        "--warmup-adaptive-load",
        "--warmup_adaptive_load",
        dest="warmup_adaptive_load",
        type=int,
        default=1,
        help="Enable adaptive load control during warmup (1=enabled, 0=disabled)",
    )
    client_parser.add_argument(
        "--warmup-initial-inflight",
        type=int,
        default=2,
        help="Initial max inflight per thread when adaptive load is enabled",
    )

    client_parser.add_argument(
        "--use-same-thread-client",
        type=int,
        default=1,
        help="Use createSameThreadClient() to eliminate cross-thread hops (1=enabled, 0=disabled)",
    )

    # Workload configuration
    client_parser.add_argument(
        "--key-count",
        type=int,
        default=100000,
        help="Number of unique keys in the key space",
    )
    client_parser.add_argument(
        "--value-size-min",
        type=int,
        default=64,
        help="Minimum value size in bytes",
    )
    client_parser.add_argument(
        "--value-size-max",
        type=int,
        default=1024,
        help="Maximum value size in bytes",
    )
    client_parser.add_argument(
        "--get-ratio",
        type=float,
        default=0.9,
        help="Ratio of GET operations (vs SET operations)",
    )
    # Traffic distribution configuration
    client_parser.add_argument(
        "--use-distribution",
        type=int,
        default=0,
        help="Use production traffic distribution for key/value sizes (set to non-zero to enable)",
    )
    client_parser.add_argument(
        "--distribution-config",
        type=str,
        default="",
        help="Path to JSON file with traffic distribution config",
    )

    # Zipfian distribution configuration
    client_parser.add_argument(
        "--zipfian",
        type=int,
        default=0,
        help="Enable Zipfian key distribution for hot-key access patterns (set to non-zero to enable)",
    )
    client_parser.add_argument(
        "--zipfian-skew",
        type=float,
        default=0.99,
        help="Zipfian skew parameter (0.99 = standard Zipf)",
    )
    client_parser.add_argument(
        "--hot-key-ratio",
        type=float,
        default=0.0,
        help="Fraction of keys that are 'hot' (0.0 = disabled, use pure Zipfian)",
    )

    # Admin server coordination for multi-client benchmarks
    client_parser.add_argument(
        "--admin-port",
        type=int,
        default=0,
        help="Admin server port for multi-client coordination (0 = disabled). "
        "Uses server_host since admin server runs on same machine as cache server.",
    )

    client_parser.add_argument(
        "--process-ramp-seconds",
        type=int,
        default=0,
        help="Spread coordinated client-process starts over this many seconds",
    )

    client_parser.add_argument(
        "--failures-until-tko",
        type=int,
        default=0,
        help="Number of consecutive failures before mcrouter marks server as TKO "
        "(0 = mcrouter default of 3). Production typically uses 12-32.",
    )

    client_parser.add_argument(
        "--verbose",
        type=int,
        default=0,
        help="Enable verbose logging (set to non-zero to enable)",
    )
    client_parser.add_argument(
        "--real", action="store_true", help="Actually run the command"
    )
    client_parser.add_argument(
        "--warmup-max-inflight",
        "--warmup_max_inflight",
        dest="warmup_max_inflight",
        type=int,
        default=0,
        help="Max inflight during warmup (0 = use max_inflight)",
    )

    # Set default functions
    server_parser.set_defaults(func=run_server)
    client_parser.set_defaults(func=run_client)

    return parser


def main() -> None:
    parser = init_parser()
    args = parser.parse_args()

    if args.real:
        binary = (
            pathlib.Path(UCACHE_BENCH_DIR)
            / args.command
            / f"ucachebench_{args.command}"
        )
        validate_executable(binary)
    args.func(args)


if __name__ == "__main__":
    main()
