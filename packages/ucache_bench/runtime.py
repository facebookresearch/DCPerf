# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

from __future__ import annotations

import argparse
import base64
import copy
import csv
import datetime
import errno
import ipaddress
import json
import logging
import math
import os
import pathlib
import re
import shlex
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from fractions import Fraction
from typing import Any, cast, TYPE_CHECKING

if TYPE_CHECKING:
    import cea.chips.benchpress.packages.ucache_bench.affinity as affinity
    import cea.chips.benchpress.packages.ucache_bench.sizing as sizing
elif __package__:
    from . import affinity, sizing  # @manual
else:
    import affinity  # @manual=//cea/chips/benchpress/packages/ucache_bench:affinity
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


def write_instructions(args: argparse.Namespace, directory: pathlib.Path) -> None:
    hostname = socket.getfqdn()
    root = pathlib.Path(os.environ.get("BENCHPRESS_ROOT", os.getcwd()))
    entrypoint = (
        "./benchpress" if (root / "benchpress").is_file() else "./benchpress_cli.py"
    )
    instructions = [
        f"UCacheBench server: {hostname}:{args.port}",
        f"Run this command on EACH of {args.num_client_hosts} separate client hosts:",
    ]
    inputs = json.dumps(
        {
            "server_host": hostname,
            "server_port": args.port,
            "admin_port": args.admin_port,
            "autosize_client": 1,
        }
    )
    instructions.append(
        f"{entrypoint} run ucache_bench_memory -r client -i " + shlex.quote(inputs)
    )
    instructions.append(
        "Clients fetch the server configuration and launch their processes. "
        "With server warmup enabled, they wait for population and receive key ranges "
        "and object sizes from the control plane. The server calibrates load when "
        "enabled, then coordinates measurement."
    )
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / "client_instructions.tmp"
    temporary.write_text("\n".join(instructions) + "\n")
    temporary.replace(directory / "client_instructions.txt")


def publish_when_ready(
    args: argparse.Namespace, directory: pathlib.Path, stop: threading.Event
) -> None:
    while not stop.is_set():
        try:
            with socket.create_connection(("localhost", args.admin_port), timeout=1):
                pass
        except OSError:
            stop.wait(1)
            continue
        write_instructions(args, directory)
        return


def fetch_plan(host: str, port: int) -> dict[str, Any]:
    for retry in range(6):
        try:
            with socket.create_connection((host, port), timeout=30) as connection:
                connection.sendall(b"CONFIG\n")
                with connection.makefile("r") as reader:
                    for line in reader:
                        if line.startswith("CONFIG "):
                            return json.loads(base64.urlsafe_b64decode(line.split()[1]))
                        if line.startswith("ERROR"):
                            raise RuntimeError(line.strip())
            raise RuntimeError("Server did not provide a runtime client configuration")
        except OSError:
            if retry == 5:
                raise
            logger.warning("Runtime plan transport failed; retry %s/5", retry + 1)
            time.sleep(min(2**retry, 10))
    raise AssertionError("Unreachable runtime plan retry state")


def wait_for_control_plane(port: int, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Control plane exited before listening")
        try:
            with socket.create_connection(("localhost", port), timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("Control plane did not start listening")


def source_addresses(interface: str, count: int) -> list[str]:
    links = json.loads(
        subprocess.check_output(
            ["ip", "-j", "-6", "addr", "show", "dev", interface, "scope", "global"],
            text=True,
        )
    )
    addresses = [
        entry["local"]
        for link in links
        for entry in link.get("addr_info", [])
        if entry.get("local")
        and not entry.get("deprecated", False)
        and "tentative" not in entry.get("flags", [])
    ]
    if not addresses:
        raise RuntimeError(f"No global IPv6 source address on {interface}")
    prefix = int(ipaddress.IPv6Address(addresses[0])) & ~0xFFFF
    offset = 0x1000 + uuid.uuid4().int % (0xE000 - count)
    generated = [str(ipaddress.IPv6Address(prefix + offset + i)) for i in range(count)]
    if set(generated) & set(addresses):
        raise RuntimeError(
            "Generated source addresses overlap configured addresses; retry"
        )
    return generated


def client_command(script: pathlib.Path, params: dict[str, Any]) -> list[str]:
    return [sys.executable, "-u", str(script), "client", "--real"] + [
        f"--{name.replace('_', '-')}={value}" for name, value in params.items()
    ]


def placed_client_command(
    script: pathlib.Path, params: dict[str, Any], cpus: list[int]
) -> list[str]:
    command = client_command(script, params)
    if not cpus:
        return command
    mask = ",".join(map(str, cpus))
    print(f"Client process CPU assignment: {mask}", flush=True)
    return ["taskset", "--cpu-list", mask, *command]


def wait_for_source_addresses(
    addresses: list[str],
    server_host: str,
    server_port: int,
    timeout_seconds: float = 120,
) -> None:
    # ast-grep-ignore: python/python-dns-deps
    destination = socket.getaddrinfo(
        server_host, server_port, socket.AF_INET6, socket.SOCK_STREAM
    )[0][4]
    pending = addresses.copy()
    deadline = time.monotonic() + timeout_seconds
    while pending:
        for address in pending.copy():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Source addresses cannot reach {server_host}:{server_port}: {pending}"
                )
            try:
                with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as connection:
                    connection.settimeout(min(1.0, remaining))
                    connection.bind((address, 0))
                    connection.connect(destination)
            except OSError:
                continue
            pending.remove(address)
        if pending:
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def client_health(output: str) -> dict[str, Any]:
    match = re.search(r"OPEN_LOOP_ACCOUNTING ([^\n]+)", output)
    if match is None:
        raise ValueError("Client output lacks open-loop accounting")
    values = dict(part.split("=", 1) for part in match.group(1).split())
    scheduled = int(values["scheduled"])
    dropped = sum(
        int(values[name])
        for name in ("dropped_late", "dropped_at_cap", "dropped_at_window_end")
    )
    errors = sum(
        int(values[name])
        for name in ("completed_error", "timeouts", "local_rejections")
    )
    result: dict[str, Any] = {
        "scheduled": scheduled,
        "dropped": dropped,
        "errors": errors,
        "pacing_drop_rate": dropped / scheduled if scheduled > 0 else None,
        "saturated": scheduled == 0 or dropped / max(1, scheduled) > 0.001,
        "conserved": values["scheduled_conserved"] == "true"
        and values["dispatched_conserved"] == "true",
    }
    return result


def interrupt_launch(signum, frame) -> None:
    raise KeyboardInterrupt(f"Client launcher interrupted by signal {signum}")


def launch_clients(
    args: argparse.Namespace, binary_dir: pathlib.Path, script: pathlib.Path
) -> None:
    plan = fetch_plan(args.server_host, args.admin_port)
    max_protocol_error_rate = parse_protocol_error_rate(
        str(plan.get("max_protocol_error_rate", DEFAULT_MAX_PROTOCOL_ERROR_RATE))
    )
    if not isinstance(plan.get("processes"), int) or not 1 <= plan["processes"] <= 64:
        raise ValueError("Invalid client process count in server plan")
    if not isinstance(plan.get("timeout_seconds"), int) or plan["timeout_seconds"] <= 0:
        raise ValueError("Invalid timeout in server plan")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", plan.get("interface", "")):
        raise ValueError("Invalid network interface in server plan")
    params = plan["params"] | {
        "server_host": args.server_host,
        "server_port": args.server_port,
        "admin_port": args.admin_port,
        "nic_channel_ratio": 0,
    }
    # Bind one routable source address per process.
    interface = plan["interface"]
    addresses = source_addresses(interface, plan["processes"])
    binder = binary_dir / "client" / "bind_source.so"
    if not binder.is_file():
        raise FileNotFoundError(f"Missing source binding library: {binder}")
    output_dir = binary_dir / ("client_run_" + uuid.uuid4().hex)
    output_dir.mkdir()
    (output_dir / "plan.json").write_text(json.dumps(plan, indent=2))
    cpu_assignments = (
        affinity.client_cpu_assignments(plan["processes"])
        if args.client_cpu_affinity
        else [[] for _ in range(plan["processes"])]
    )
    (output_dir / "cpu-affinity.json").write_text(
        json.dumps(
            {
                "allowed_cpus": sorted(os.sched_getaffinity(0)),
                "processes": cpu_assignments,
            },
            indent=2,
        )
    )
    children = []
    added = []
    handles = []
    deadline = time.monotonic() + plan["timeout_seconds"]
    old_handler = signal.signal(signal.SIGTERM, interrupt_launch)
    try:
        for address in addresses:
            subprocess.run(
                [
                    "ip",
                    "-6",
                    "addr",
                    "add",
                    address + "/128",
                    "dev",
                    interface,
                    "nodad",
                ],
                check=True,
            )
            added.append(address)
        wait_for_source_addresses(addresses, args.server_host, args.server_port)
        for index, address in enumerate(addresses):
            env = os.environ.copy()
            env.pop("BIND_ADDRESSES", None)
            env["BIND_ADDRESS"] = address
            env["LD_PRELOAD"] = str(binder) + (
                ":" + env["LD_PRELOAD"] if env.get("LD_PRELOAD") else ""
            )
            env["UCACHE_BENCH_LOG_PATH"] = str(
                output_dir / f"client-{index}-output.log"
            )
            handle = (output_dir / f"client-{index}.log").open("w")
            handles.append(handle)
            process_params = (
                params
                | plan.get("process_params", [{}] * len(addresses))[index]
                | {
                    "server_host": args.server_host,
                    "nic_channel_ratio": 0,
                }
            )
            cpus = cpu_assignments[index]
            command = placed_client_command(script, process_params, cpus)
            children.append(
                subprocess.Popen(
                    command,
                    env=env,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            )
            time.sleep(0.2)
        codes = [
            child.wait(timeout=max(1, deadline - time.monotonic()))
            for child in children
        ]
        health = [
            client_health((output_dir / f"client-{index}.log").read_text())
            for index in range(len(children))
        ]
        result = {
            "hostname": socket.getfqdn(),
            "codes": codes,
            "processes": health,
            "client_host_saturated": any(row["saturated"] for row in health),
            **reliability_summary(health, max_protocol_error_rate),
        }
        (output_dir / "client-health.json").write_text(json.dumps(result, indent=2))
        if "process_params" in plan:
            report_group_health(args.server_host, args.admin_port, result)
        print("CLIENT_HOST_HEALTH " + json.dumps(result), flush=True)
        validate_client_health(
            result,
            require_reliability=not plan.get("aggregate_reliability_validation", False),
            artifact_dir=output_dir,
        )
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            cleanup_clients(children, added, interface, handles)
        finally:
            signal.signal(signal.SIGTERM, old_handler)


def cleanup_clients(children, addresses, interface, handles) -> None:
    for child in children:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    for child in children:
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
    for address in addresses:
        subprocess.run(
            ["ip", "-6", "addr", "del", address + "/128", "dev", interface], check=True
        )
    for handle in handles:
        handle.close()


def server_instance_count(override: int = 0) -> int:
    topology = sizing.detect_hardware()
    allowed = set(os.sched_getaffinity(0))
    nodes = sum(
        bool(set(affinity.expand_cpu_list(path.read_text())) & allowed)
        for path in affinity.NODE_ROOT.glob("node[0-9]*/cpulist")
    )
    count = override or max(math.ceil(topology.physical_cores / 128), nodes)
    if not 1 <= count <= topology.physical_cores:
        raise ValueError("Server instances must fit the available physical cores")
    return count


def server_group_plan(args: argparse.Namespace, count: int) -> dict[str, Any]:
    if not args.server_warmup:
        raise ValueError("Multiple server instances require --server-warmup=1")
    if args.cpu_criterion != "process":
        raise ValueError("Multiple server instances require process CPU calibration")
    original = vars(args).copy()
    topology = sizing.detect_hardware()
    shape = resolve_client_shape(args, topology)
    quantum = shape.client_hosts * count
    args.client_processes = math.ceil(shape.total_processes / quantum) * quantum
    resolved = resolve_server(args)
    assignments = affinity.client_cpu_assignments(count)
    if count > topology.physical_cores:
        raise ValueError("Server instances cannot share physical cores")
    hosts = args.num_client_hosts
    quantum = hosts * count
    processes = math.ceil(args.num_clients / quantum) * quantum
    if processes > 64:
        raise ValueError("At most 64 total client processes are supported")
    per_instance = processes // count
    params = resolved["client_plan"]["params"]
    proxies = int(params["num_proxies"])
    connections = (int(params["additional_fanout"]) + 1) * proxies * per_instance
    total_qps = args.fixed_qps or resolved["client_plan"]["aggregate_offered_qps"]
    if args.fixed_qps and (total_qps % processes or total_qps // processes < proxies):
        raise ValueError("Fixed QPS must divide across all instance client processes")
    coordinator_port = original["admin_port"]
    if coordinator_port <= 0:
        coordinator_port = args.port + 2 * count + 1
    ports = [args.control_plane_port, coordinator_port]
    ports.extend(args.port + offset for offset in range(2 * count))
    if len(set(ports)) != len(ports) or any(not 1 <= port <= 65535 for port in ports):
        raise ValueError(
            "Instance, control-plane and coordinator ports must be unique and valid"
        )
    memory_parts = affinity.split_evenly(args.memory_mb, count)
    if min(memory_parts) < 64:
        raise ValueError("Each server instance requires at least 64 MiB of cache")
    instances = []
    process_params = []
    for index, cpus in enumerate(assignments):
        port = args.port + index * 2
        child = {
            key: value
            for key, value in original.items()
            if key not in ("func", "command")
        }
        child.update(
            autosize=1,
            server_instances=1,
            port=port,
            admin_port=port + 1,
            memory_mb=memory_parts[index],
            hash_power=original["hash_power"]
            or sizing.calculate_hash_power(memory_parts[index]),
            rpc_io_threads=original["rpc_io_threads"] or len(cpus),
            num_clients=per_instance,
            client_processes=per_instance,
            client_proxies=proxies,
            num_client_hosts=hosts,
            total_connections=connections,
            nic_channel_ratio=0,
            aggregate_qps=0
            if args.fixed_qps
            else total_qps // processes * per_instance,
            fixed_qps=total_qps // processes * per_instance if args.fixed_qps else 0,
            server_numa_interleave=args.server_numa_interleave,
            control_plane_external=1,
            control_plane_servers=count,
            measurement_coordinator_port=coordinator_port,
        )
        instance_params = params | {
            "admin_port": port + 1,
            "server_port": port,
            "control_server_port": port,
            "open_loop_qps": total_qps // processes,
        }
        process_params.extend([instance_params] * (per_instance // hosts))
        instances.append({"index": index, "port": port, "cpus": cpus, "args": child})
    return {
        "hardware": resolved["hardware"],
        "instances": instances,
        "cache_memory_mb": args.memory_mb,
        "coordinator_port": coordinator_port,
        "client_plan": resolved["client_plan"]
        | {
            "processes": processes // hosts,
            "aggregate_offered_qps": total_qps // processes * processes,
            "process_params": process_params,
            "aggregate_reliability_validation": True,
        },
    }


class ServerGroupState:
    def __init__(self, plan: dict[str, Any], event_path: pathlib.Path | None = None):
        self.plan = plan
        self.event_path = event_path
        self.condition = threading.Condition()
        self.ready: dict[int, int] = {}
        self.barrier_deadlines: dict[int, float] = {}
        self.progress: dict[int, dict[str, Any]] = {}
        self.progress_version = 0
        self.failure: str | None = None
        self.start_ns: int | None = None
        self.health: dict[str, dict[str, Any]] = {}
        self.stopped = False

    def record_event(self, event: str, **fields: Any) -> None:
        record = {"event": event, "coordinator_wall_time_ns": str(time.time_ns())}
        record.update(fields)
        encoded = json.dumps(record)
        logger.info("COORDINATOR_EVENT %s", encoded)
        if self.event_path is not None:
            with self.event_path.open("a") as handle:
                handle.write(encoded + "\n")

    def report_progress(
        self,
        port: int,
        step: int,
        phase: str,
        wall_ns: int,
        qps: int,
        cpu: float,
        reason: str = "",
    ) -> None:
        phases = ["settling", "sampling", "sample-complete", "calibrated", "failed"]
        instance = next(
            (row for row in self.plan["instances"] if row["port"] == port), None
        )
        if (
            instance is None
            or phase not in phases
            or not 0 <= step <= instance["args"]["calibration_max_steps"]
            or (step == 0 and phase not in {"calibrated", "failed"})
            or wall_ns <= 0
            or qps < 0
            or not math.isfinite(cpu)
            or cpu < -1
        ):
            raise ValueError("Invalid instance calibration progress")
        with self.condition:
            previous = self.progress.get(port)
            if previous is not None:
                order = (step, phases.index(phase))
                prior = (previous["step"], phases.index(previous["phase"]))
                if order == prior:
                    return
                if (
                    order < prior
                    or previous["phase"] == "failed"
                    or (previous["phase"] == "calibrated" and phase != "failed")
                ):
                    raise ValueError("Instance calibration progress went backwards")
            self.progress[port] = {
                "port": port,
                "step": step,
                "phase": phase,
                "wall_time_ns": str(wall_ns),
                "logical_qps": qps,
                "process_cpu": cpu if cpu >= 0 else None,
            }
            if reason:
                self.progress[port]["reason"] = reason
            self.progress_version += 1
            self.record_event("calibration-progress", **self.progress[port])
            if phase == "failed":
                self.failure = (
                    f"Server instance {port} failed calibration or barrier waiting"
                )
                if reason:
                    self.failure += ": " + reason
            self.condition.notify_all()

    def measurement_status(self, port: int, guard: int, max_wait: int) -> str:
        instance = next(
            (row for row in self.plan["instances"] if row["port"] == port), None
        )
        if instance is None:
            raise ValueError("Unknown server instance")
        args = instance["args"]
        wait_limit = min(
            (args["calibration_interval_seconds"] + 35) * args["calibration_max_steps"],
            self.plan["client_plan"]["timeout_seconds"],
        )
        if not 10 <= guard <= 3600 or not 0 < max_wait <= wait_limit:
            raise ValueError("Invalid measurement guard or barrier timeout")
        with self.condition:
            if self.stopped or self.failure is not None:
                raise RuntimeError(
                    self.failure or "Instance measurement barrier aborted"
                )
            if port in self.ready and self.ready[port] != guard:
                raise ValueError("Instance measurement guard changed")
            if port not in self.ready:
                self.barrier_deadlines[port] = time.monotonic() + max_wait
                self.progress_version += 1
                self.record_event("barrier-enter", port=port, max_wait_seconds=max_wait)
            if any(
                time.monotonic() >= deadline
                for deadline in self.barrier_deadlines.values()
            ):
                self.failure = "Instance measurement barrier total wait exceeded"
                self.record_event("barrier-timeout", progress=self.progress)
                self.condition.notify_all()
                raise RuntimeError(self.failure)
            self.ready[port] = guard
            if len(self.ready) == len(self.plan["instances"]) and self.start_ns is None:
                self.start_ns = time.time_ns() + max(self.ready.values()) * 10**9
                duration = self.plan["client_plan"]["params"]["duration_seconds"]
                self.plan["measurement_schedule"] = {
                    "wall_start_ns": str(self.start_ns),
                    "wall_end_ns": str(self.start_ns + duration * 10**9),
                    "duration_seconds": str(duration),
                }
                self.record_event("barrier-release", wall_start_ns=str(self.start_ns))
                self.condition.notify_all()
            if self.start_ns is not None:
                return "MEASUREMENT_START " + str(self.start_ns)
            snapshot = {"ready_ports": sorted(self.ready), "instances": self.progress}
            return (
                f"BARRIER_PROGRESS {self.progress_version} {time.time_ns()} "
                + json.dumps(snapshot)
            )

    def report_health(self, result: dict[str, Any]) -> None:
        try:
            validate_client_health(result, require_reliability=False)
        except RuntimeError as error:
            result = result | {"validation_error": str(error)}
        if len(result["processes"]) != self.plan["client_plan"]["processes"]:
            raise ValueError("Incomplete client-host accounting")
        hostname = result["hostname"]
        if not isinstance(hostname, str) or not hostname:
            raise ValueError("Client hostname is required")
        with self.condition:
            if (
                hostname not in self.health
                and len(self.health) >= self.plan["client_plan"]["hosts"]
            ):
                raise ValueError("Too many client hosts")
            self.health[hostname] = result
            self.condition.notify_all()

    def wait_for_health(self, timeout: float = 120) -> dict[str, dict[str, Any]]:
        with self.condition:
            self.condition.wait_for(
                lambda: self.stopped
                or len(self.health) == self.plan["client_plan"]["hosts"],
                timeout=timeout,
            )
            return copy.deepcopy(self.health)

    def stop(self) -> None:
        with self.condition:
            self.stopped = True
            self.condition.notify_all()


class ServerGroupHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        state = cast(ServerGroupService, self.server).group_state
        self.connection.settimeout(30)
        request = self.rfile.readline(1024 * 1024).decode().strip()
        try:
            if request == "CONFIG":
                encoded = base64.urlsafe_b64encode(
                    json.dumps(state.plan["client_plan"]).encode()
                ).decode()
                response = "CONFIG " + encoded
            elif request.startswith("READY "):
                _, port, guard, max_wait = request.split()
                response = state.measurement_status(
                    int(port), int(guard), int(max_wait)
                )
            elif request.startswith("PROGRESS "):
                fields = request.split(maxsplit=7)
                _, port, step, phase, wall_ns, qps, cpu = fields[:7]
                state.report_progress(
                    int(port),
                    int(step),
                    phase,
                    int(wall_ns),
                    int(qps),
                    float(cpu),
                    fields[7] if len(fields) > 7 else "",
                )
                response = "OK"
            elif request.startswith("HEALTH "):
                state.report_health(json.loads(request[7:]))
                response = "OK"
            else:
                response = "ERROR Unknown supervisor command"
        except (ValueError, RuntimeError, KeyError) as error:
            response = "ERROR " + str(error)
        self.wfile.write((response + "\n").encode())


class ServerGroupService(socketserver.ThreadingTCPServer):
    address_family = socket.AF_INET6
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int, state: ServerGroupState):
        self.group_state = state
        super().__init__(("::", port), ServerGroupHandler)

    def server_bind(self) -> None:
        for retry in range(6):
            try:
                super().server_bind()
                return
            except OSError as error:
                if error.errno != errno.EADDRINUSE or retry == 5:
                    raise
                delay = 2**retry
                logger.warning(
                    "Coordinator port %s is busy; bind retry %s/5 in %s seconds",
                    self.server_address[1],
                    retry + 1,
                    delay,
                )
                time.sleep(delay)


def server_command(script: pathlib.Path, params: dict[str, Any]) -> list[str]:
    command = [sys.executable, "-u", str(script), "server"]
    for name, value in params.items():
        if value is None:
            continue
        if name == "real":
            if value:
                command.append("--real")
        else:
            command.append(f"--{name.replace('_', '-')}={value}")
    return command


def instance_metrics(output: str) -> dict[str, Any]:
    final = output.rsplit("UCACHEBENCH SERVER RESULTS", 1)[-1]
    counts = {
        "get_operations": r"GET requests:\s+(\d+)",
        "get_hits": r"GET hits:\s+(\d+)",
        "get_misses": r"GET misses:\s+(\d+)",
        "set_operations": r"SET requests:\s+(\d+)",
        "delete_operations": r"DELETE requests:\s+(\d+)",
        "total_operations": r"Total ops:\s+(\d+)",
    }
    result: dict[str, Any] = {}
    for name, pattern in counts.items():
        match = re.search(pattern, final)
        if not match:
            raise ValueError(f"Server output lacks {name}")
        result[name] = int(match[1])
    qps = re.search(r"Performance:\s*\n\s*QPS:\s+([\d.]+)", output)
    cpu = re.search(r"CPU_ACCEPTANCE_RESULT [^\n]*\bcpu=([\d.]+)", output)
    if not qps or not cpu:
        raise ValueError("Server output lacks final QPS or CPU measurement")
    result.update(qps=float(qps[1]), process_cpu_percent=float(cpu[1]) * 100)
    return result


def aggregate_server_results(
    plan: dict[str, Any], directory: pathlib.Path, health: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    instances = []
    for instance in plan["instances"]:
        path = directory / "instances" / str(instance["index"])
        outcome = json.loads((path / "server-result.json").read_text())
        metrics = instance_metrics((path / "server_output.log").read_text())
        instances.append(instance | {"measurement": outcome, "metrics": metrics})
    complete = all(row["measurement"]["measurement_complete"] for row in instances)
    windows = [row["measurement"]["measurement_window"] for row in instances]
    common_window = plan.get("measurement_schedule", windows[0])
    complete = complete and all(
        window["duration_seconds"] == common_window["duration_seconds"]
        and all(
            abs(int(window[key]) - int(common_window[key])) <= 10_000_000
            for key in ("wall_start_ns", "wall_end_ns")
        )
        for window in windows
    )
    client_accounting_passed = all(
        not any(host["codes"])
        and host["accounting_valid"]
        and host["attempted"] > 0
        and all(row["conserved"] for row in host["processes"])
        for host in health.values()
    )
    clients = [row for host in health.values() for row in host["processes"]]
    reliability = reliability_summary(
        clients, plan["client_plan"]["max_protocol_error_rate"]
    )
    totals = {
        name: sum(row["metrics"][name] for row in instances)
        for name in (
            "get_operations",
            "get_hits",
            "get_misses",
            "set_operations",
            "delete_operations",
            "total_operations",
            "qps",
        )
    }
    hits = totals["get_hits"] + totals["get_misses"]
    hit_ratio = 100 * totals["get_hits"] / hits if hits else 0
    cpu_passed = all(row["measurement"]["cpu_acceptance_passed"] for row in instances)
    cores = sum(len(row["cpus"]) for row in instances)
    cpu = (
        sum(
            row["metrics"]["process_cpu_percent"] * len(row["cpus"])
            for row in instances
        )
        / cores
    )
    accepted = (
        complete
        and client_accounting_passed
        and cpu_passed
        and 82 <= hit_ratio <= 86
        and reliability["reliability_passed"]
        and len(health) == plan["client_plan"]["hosts"]
    )
    return {
        **totals,
        "source": "server_instances",
        "instances": instances,
        "measurement_complete": complete,
        "measurement_window": common_window if complete else {},
        "measurement_window_tolerance_ms": 10,
        "duration_seconds": int(windows[0]["duration_seconds"]) if complete else None,
        "cpu_acceptance_passed": cpu_passed,
        "client_accounting_passed": client_accounting_passed,
        "process_cpu_percent": cpu,
        "hit_ratio_percent": hit_ratio,
        "client_health": health,
        "reliability": reliability,
        "accepted": accepted,
        "shutdown": {
            "warning": any(
                row["measurement"]["shutdown"]["warning"] for row in instances
            )
        },
    }


def launch_servers(
    args: argparse.Namespace, binary_dir: pathlib.Path, script: pathlib.Path, count: int
) -> None:
    plan = server_group_plan(args, count)
    print("RUNTIME_CONFIGURATION " + json.dumps(plan), flush=True)
    if not args.real:
        for instance in plan["instances"]:
            print(shlex.join(server_command(script, instance["args"])))
        return
    directory = binary_dir / ("server_run_" + uuid.uuid4().hex)
    directory.mkdir()
    (binary_dir / "latest_server_run.txt").write_text(str(directory))
    (directory / "runtime_configuration.json").write_text(json.dumps(plan, indent=2))
    state = ServerGroupState(plan, directory / "coordinator_events.jsonl")
    children = []
    handles = []
    old_handler = signal.signal(signal.SIGTERM, interrupt_launch)
    try:
        with ServerGroupService(plan["coordinator_port"], state) as service:
            thread = threading.Thread(target=service.serve_forever)
            thread.start()
            try:
                handle = (directory / "control_plane.log").open("w")
                handles.append(handle)
                control = subprocess.Popen(
                    [
                        str(binary_dir / "server/ucachebench_server"),
                        "--control_plane_only=true",
                        f"--control_plane_port={args.control_plane_port}",
                        f"--control_plane_servers={count}",
                        f"--control_server_hostname={socket.getfqdn()}",
                        f"--distribution_config={args.distribution_config}",
                    ],
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                children.append(control)
                wait_for_control_plane(args.control_plane_port, control)
                for instance in plan["instances"]:
                    path = directory / "instances" / str(instance["index"])
                    path.mkdir(parents=True)
                    (path / "cpu-affinity.json").write_text(
                        json.dumps(instance["cpus"])
                    )
                    env = os.environ | {
                        "UCACHE_BENCH_SUPERVISED": "1",
                        "UCACHE_BENCH_STATE_DIR": str(path),
                        "UCACHE_BENCH_LOG_PATH": str(path / "server_output.log"),
                    }
                    handle = (path / "runner.log").open("w")
                    handles.append(handle)
                    command = [
                        "taskset",
                        "--cpu-list",
                        ",".join(map(str, instance["cpus"])),
                        *server_command(script, instance["args"]),
                    ]
                    children.append(
                        subprocess.Popen(
                            command,
                            env=env,
                            stdout=handle,
                            stderr=subprocess.STDOUT,
                            start_new_session=True,
                        )
                    )
                args.admin_port = plan["coordinator_port"]
                write_instructions(args, binary_dir)
                print((binary_dir / "client_instructions.txt").read_text(), flush=True)
                deadline = time.monotonic() + args.timeout_seconds
                while any(child.poll() is None for child in children[1:]):
                    if control.poll() is not None or any(
                        child.poll() not in (None, 0) for child in children[1:]
                    ):
                        raise RuntimeError(f"Server group failed; see {directory}")
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Server group timed out; see {directory}")
                    with state.condition:
                        state.condition.wait(1)
                if any(child.returncode for child in children[1:]):
                    raise RuntimeError(f"Server instance failed; see {directory}")
                health = state.wait_for_health()
                result = aggregate_server_results(plan, directory, health)
                write_measurement_artifacts(directory, result)
                write_measurement_artifacts(binary_dir, result)
                print("UCACHEBENCH_CLUSTER_RESULT " + json.dumps(result), flush=True)
                if not result["accepted"]:
                    raise RuntimeError(
                        f"Server group measurement gates failed; see {directory}"
                    )
            finally:
                state.stop()
                service.shutdown()
                thread.join()
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as error:
        failure = {
            "accepted": False,
            "supervisor_failure": str(error),
            "processes": [
                {"pid": child.pid, "exit_code": child.poll()} for child in children
            ],
        }
        (directory / "supervisor-result.json").write_text(json.dumps(failure, indent=2))
        print("UCACHEBENCH_CLUSTER_RESULT " + json.dumps(failure), flush=True)
        raise
    finally:
        try:
            cleanup_clients(children, [], "", handles)
        finally:
            signal.signal(signal.SIGTERM, old_handler)


def report_group_health(host: str, port: int, result: dict[str, Any]) -> None:
    for retry in range(6):
        try:
            with socket.create_connection((host, port), timeout=5) as connection:
                connection.sendall(("HEALTH " + json.dumps(result) + "\n").encode())
                with connection.makefile("r") as reader:
                    response = reader.readline()
            if response.strip() != "OK":
                raise RuntimeError(
                    "Supervisor rejected client accounting: " + response.strip()
                )
            return
        except OSError:
            if retry == 5:
                raise
            logger.warning("Client accounting transport failed; retry %s/5", retry + 1)
            time.sleep(min(2**retry, 10))
