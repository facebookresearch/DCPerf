# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

from __future__ import annotations

import argparse
import base64
import csv
import datetime
import json
import logging
import math
import os
import pathlib
import re
from fractions import Fraction
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    import cea.chips.benchpress.packages.ucache_bench.sizing as sizing
elif __package__:
    from . import sizing  # @manual
else:
    import sizing  # @manual=//cea/chips/benchpress/packages/ucache_bench:sizing

logger: logging.Logger = logging.getLogger(__name__)

DEFAULT_MAX_PROTOCOL_ERROR_RATE = 0.002


def server_measurement_result(
    output: str, returncode: int, duration: int, expected_clients: int
) -> dict[str, Any]:
    def fields(marker: str) -> dict[str, str]:
        match = re.search(r"^" + re.escape(marker) + r" ([^\n]+)$", output, re.M)
        return dict(part.split("=", 1) for part in match[1].split()) if match else {}

    completion = fields("BENCHMARK_MEASUREMENT_COMPLETE")
    window = fields("[AdminServer] MEASUREMENT_WINDOW")
    cpu = fields("CPU_ACCEPTANCE_RESULT")
    complete = False
    if completion and window:
        start = int(window["wall_start_ns"])
        end = int(window["wall_end_ns"])
        complete = (
            expected_clients > 0
            and int(completion["expected_clients"]) == expected_clients
            and int(completion["completed_clients"]) == expected_clients
            and int(completion["duration_seconds"]) == duration
            and int(window["duration_seconds"]) == duration
            and duration - 0.01 <= (end - start) / 1e9 <= duration + 1
            and "UCACHEBENCH SERVER RESULTS" in output
            and bool(re.search(r"Performance:\s*\n\s*QPS:\s+[\d.]+", output))
        )
    shutdown_started = "THRIFT_SHUTDOWN_START\n" in output
    result: dict[str, Any] = {
        "measurement_complete": complete,
        "cpu_acceptance_passed": cpu.get("passed") == "true",
        "shutdown": {
            "exit_code": returncode,
            "status": "clean" if returncode == 0 else "failed",
            "warning": complete and shutdown_started and returncode != 0,
        },
        "measurement_window": window,
    }
    drain = fields("THRIFT_SHUTDOWN_COMPLETE")
    if drain:
        result["shutdown"]["duration_seconds"] = float(drain["duration_seconds"])
    return result


def write_measurement_artifacts(
    directory: pathlib.Path, result: dict[str, Any]
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / "server-result.json.tmp"
    with temporary.open("w") as handle:
        json.dump(result, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(directory / "server-result.json")
    if not result["measurement_complete"]:
        return
    temporary = directory / "breakdown.csv.tmp"
    with temporary.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["operation_name", "timestamp_type", "timestamp", "sub_operation_name"]
        )
        for kind in ("start", "end"):
            ns = int(result["measurement_window"][f"wall_{kind}_ns"])
            timestamp = datetime.datetime.fromtimestamp(ns / 1e9).strftime(
                "%Y-%m-%d %H:%M:%S.%f"
            )
            writer.writerow(["main_benchmark", kind, timestamp, ""])
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(directory / "breakdown.csv")


def parse_protocol_error_rate(value: str) -> float:
    rate = float(value)
    if not math.isfinite(rate) or not 0 <= rate <= 1:
        raise argparse.ArgumentTypeError(
            "--max-protocol-error-rate must be finite and in [0, 1]"
        )
    return rate


def reliability_summary(
    processes: list[dict[str, Any]],
    max_protocol_error_rate: float = DEFAULT_MAX_PROTOCOL_ERROR_RATE,
) -> dict[str, Any]:
    max_protocol_error_rate = parse_protocol_error_rate(str(max_protocol_error_rate))
    budget = Fraction(str(max_protocol_error_rate))
    scheduled = sum(row["scheduled"] for row in processes)
    dropped = sum(row["dropped"] for row in processes)
    errors = sum(row["errors"] for row in processes)
    attempted = scheduled - dropped
    valid = all(
        0 <= row["dropped"] <= row["scheduled"] and row["errors"] >= 0
        for row in processes
    )
    return {
        "scheduled": scheduled,
        "dropped": dropped,
        "attempted": attempted,
        "protocol_errors": errors,
        "protocol_error_rate": errors / attempted if attempted > 0 else None,
        "max_protocol_error_rate": max_protocol_error_rate,
        "accounting_valid": valid,
        "reliability_passed": attempted > 0
        and valid
        and errors * budget.denominator <= attempted * budget.numerator,
    }


def validate_client_health(
    result: dict[str, Any],
    *,
    require_reliability: bool = True,
    artifact_dir: pathlib.Path | None = None,
) -> None:
    if (
        any(result["codes"])
        or result["attempted"] <= 0
        or not result["accounting_valid"]
        or (require_reliability and not result["reliability_passed"])
        or any(not row["conserved"] for row in result["processes"])
    ):
        suffix = f"; see {artifact_dir}" if artifact_dir else ""
        raise RuntimeError("Client validation failed" + suffix)


CLIENT_PARAMETERS = (
    "duration_seconds",
    "warmup_seconds",
    "num_proxies",
    "num_threads",
    "max_inflight",
    "additional_fanout",
    "connection_ramp_seconds",
    "warmup_max_inflight",
    "use_same_thread_client",
    "key_count",
    "use_distribution",
    "distribution_config",
    "enable_random_source_ip",
    "process_ramp_seconds",
    "open_loop_qps",
    "open_loop_refill_on_miss",
    "open_loop_max_outstanding",
    "open_loop_max_lateness_us",
    "failures_until_tko",
)


def validate_fixed_qps(args: argparse.Namespace) -> None:
    if args.fixed_qps < 0:
        raise ValueError("--fixed-qps must be non-negative (0 = disabled)")
    if not args.fixed_qps:
        return
    if not args.autosize:
        raise ValueError("--fixed-qps requires --autosize=1")
    if args.aggregate_qps:
        raise ValueError("Use --fixed-qps or --aggregate-qps, not both")


def validate_runtime_args(args: argparse.Namespace) -> None:
    parse_protocol_error_rate(str(args.max_protocol_error_rate))
    validate_fixed_qps(args)
    if not 0 <= args.num_client_hosts <= 8:
        raise ValueError("--num-client-hosts must be in [0, 8] (0 = autosize)")
    if not 0 <= args.target_cpu <= 1:
        raise ValueError("--target-cpu must be in [0, 1]")
    for bound in (args.cpu_acceptance_min, args.cpu_acceptance_max):
        if not math.isfinite(bound) or not 0 <= bound <= 1:
            raise ValueError("CPU acceptance bounds must be finite and in [0, 1]")
    if not math.isfinite(args.target_hit_ratio) or not 0 < args.target_hit_ratio <= 1:
        raise ValueError("--target-hit-ratio must be finite and in (0, 1]")
    if not math.isfinite(args.key_range_factor) or not 0 < args.key_range_factor <= 1:
        raise ValueError("--key-range-factor must be finite and in (0, 1]")
    if (
        args.calibration_interval_seconds < 5
        or not 1 <= args.calibration_max_steps <= 16
    ):
        raise ValueError("Calibration requires intervals >=5 seconds and 1-16 steps")
    if args.warmup_seconds <= 0 or args.duration_seconds <= 0:
        raise ValueError("Warmup and measurement durations must be positive")
    if (
        min(
            args.memory_mb,
            args.hash_power,
            args.hashtable_lock_power or 0,
            args.cachelib_num_shards or 0,
            args.rpc_io_threads,
            args.client_processes,
            args.client_proxies,
            args.total_connections,
            args.aggregate_qps,
            args.key_count,
        )
        < 0
    ):
        raise ValueError("Resource overrides must be non-negative")


def resolve_client_shape(
    args: argparse.Namespace, topology: sizing.HardwareTopology
) -> sizing.ClientShape:
    variant = sizing.LoadVariant(args.variant)
    defaults = sizing.calculate_client_shape(topology, variant)
    hosts = args.num_client_hosts or defaults.client_hosts
    if args.client_processes and args.client_processes % hosts:
        raise ValueError("--client-processes must divide evenly across client hosts")
    processes = args.client_processes or defaults.total_processes
    processes = math.ceil(processes / hosts) * hosts
    if processes > 64:
        raise ValueError("At most 64 total client processes are supported")
    proxies = args.client_proxies or defaults.num_proxies
    quantum = processes * proxies
    if args.total_connections and args.total_connections % quantum:
        raise ValueError(
            "--total-connections must divide evenly across processes and proxies"
        )
    connections = (
        math.ceil((args.total_connections or defaults.total_connections) / quantum)
        * quantum
    )
    shape = sizing.ClientShape(hosts, processes // hosts, proxies, connections)
    return shape


def resolve_client_params(
    args: argparse.Namespace,
    topology: sizing.HardwareTopology,
    recommendation: sizing.Recommendation,
    shape: sizing.ClientShape,
    average_item_bytes: float,
) -> dict[str, int | float | str]:
    proxies = shape.num_proxies
    processes = shape.total_processes
    params = {
        name: recommendation.params[name]
        for name in CLIENT_PARAMETERS
        if name in recommendation.params
    }
    params.update(
        {
            "num_proxies": proxies,
            "additional_fanout": shape.additional_fanout,
            "key_count": args.key_count
            or sizing.calculate_key_count(
                args.memory_mb,
                average_item_bytes,
                args.target_hit_ratio,
                args.key_range_factor,
            ),
            "distribution_config": args.distribution_config,
            "open_loop_qps": max(
                proxies,
                (args.aggregate_qps or topology.physical_cores * 10000) // processes,
            ),
            "open_loop_refill_on_miss": args.refill_on_miss,
            "process_ramp_seconds": args.process_ramp_seconds or 64,
            "duration_seconds": args.duration_seconds,
            "warmup_seconds": args.warmup_seconds,
            "connection_timeout_ms": 5000,
            "send_timeout_ms": 5000,
        }
    )
    if getattr(args, "server_warmup", 0):
        params.update(
            control_plane_port=args.control_plane_port,
            target_hit_ratio=args.target_hit_ratio,
        )
    return params


def resolve_server(args: argparse.Namespace) -> dict[str, Any]:
    validate_runtime_args(args)
    if args.fixed_qps:
        args.aggregate_qps = args.fixed_qps
        args.auto_calibrate = 0
    topology = sizing.detect_hardware()
    variant = sizing.LoadVariant(args.variant)
    distribution_path = pathlib.Path(args.distribution_config)
    if not distribution_path.exists() and distribution_path.parent == pathlib.Path(
        "packages/ucache_bench"
    ):
        distribution_path = pathlib.Path(sizing.__file__).with_name(
            distribution_path.name
        )
    average_item_bytes = float(
        json.loads(distribution_path.read_text())["set_value_size_avg"]
    )
    recommendation = sizing.recommend(
        topology,
        variant,
        average_item_bytes=average_item_bytes,
        target_hit_ratio=args.target_hit_ratio,
        key_range_factor=args.key_range_factor,
    )
    if args.memory_mb > 0 and args.hash_power == 0:
        args.hash_power = sizing.calculate_hash_power(args.memory_mb)
    for name in (
        "memory_mb",
        "hash_power",
        "rpc_io_threads",
        "hashtable_lock_power",
        "cachelib_num_shards",
    ):
        if getattr(args, name) in (None, 0):
            setattr(args, name, recommendation.params[name])
    shape = resolve_client_shape(args, topology)
    if args.fixed_qps and (
        args.fixed_qps % shape.total_processes
        or args.fixed_qps // shape.total_processes < shape.num_proxies
    ):
        raise ValueError(
            "--fixed-qps must divide evenly across client processes "
            "and provide at least one arrival per second per proxy"
        )
    args.num_client_hosts = shape.client_hosts
    args.client_processes = shape.total_processes
    args.client_proxies = shape.num_proxies
    args.total_connections = shape.total_connections
    if args.server_numa_interleave < 0:
        args.server_numa_interleave = int(topology.numa_memory_nodes > 1)
    processes = shape.total_processes
    params = resolve_client_params(
        args, topology, recommendation, shape, average_item_bytes
    )
    args.num_clients = args.num_clients or processes
    if args.num_clients != processes:
        raise ValueError("--num-clients must equal --client-processes when autosizing")
    args.process_ramp_seconds = params["process_ramp_seconds"]
    args.full_load_stabilization_seconds = args.full_load_stabilization_seconds or 60
    calibration_budget = (
        args.calibration_max_steps * (60 + args.calibration_interval_seconds + 20)
        if args.auto_calibrate
        else 0
    )
    args.timeout_seconds = max(
        args.timeout_seconds,
        args.warmup_seconds + 1800,
        args.warmup_seconds
        + args.process_ramp_seconds
        + args.full_load_stabilization_seconds
        + calibration_budget
        + args.duration_seconds
        + 300,
    )
    args.admin_port = args.port + 1 if args.admin_port <= 0 else args.admin_port
    args.target_cpu = args.target_cpu or variant.target_cpu
    args.cpu_acceptance_min = args.cpu_acceptance_min or max(0, args.target_cpu - 0.005)
    args.cpu_acceptance_max = args.cpu_acceptance_max or min(1, args.target_cpu + 0.025)
    if args.cpu_acceptance_min > args.cpu_acceptance_max:
        raise ValueError("CPU acceptance minimum must not exceed maximum")
    args.calibration_cpu_count = topology.logical_cpus
    args.calibration_initial_qps = params["open_loop_qps"]
    plan = {
        "processes": shape.processes_per_host,
        "hosts": shape.client_hosts,
        "load_mode": "calibrated" if args.auto_calibrate else "fixed",
        "aggregate_offered_qps": int(params["open_loop_qps"]) * processes,
        "max_protocol_error_rate": args.max_protocol_error_rate,
        "params": params,
        "interface": args.interface_name,
        "timeout_seconds": args.timeout_seconds,
    }
    args.runtime_client_plan = base64.urlsafe_b64encode(
        json.dumps(plan).encode()
    ).decode()
    return {
        "hardware": recommendation.to_dict()["hardware"],
        "server": {key: value for key, value in vars(args).items() if key != "func"},
        "client_plan": plan,
    }
