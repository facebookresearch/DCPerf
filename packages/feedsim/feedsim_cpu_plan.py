#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def parse_cpulist(value: str) -> set[int]:
    cpus = set()
    for item in value.strip().split(","):
        if not item:
            continue
        bounds = [int(part) for part in item.split("-")]
        cpus.update(range(bounds[0], bounds[-1] + 1))
    return cpus


def format_cpulist(cpus: set[int]) -> str:
    ranges = []
    ordered = sorted(cpus)
    start = end = ordered[0]
    for cpu in ordered[1:]:
        if cpu == end + 1:
            end = cpu
            continue
        ranges.append(str(start) if start == end else f"{start}-{end}")
        start = end = cpu
    ranges.append(str(start) if start == end else f"{start}-{end}")
    return ",".join(ranges)


def physical_cores(cpus: set[int], cpu_root: Path) -> list[set[int]]:
    remaining = set(cpus)
    cores = []
    while remaining:
        cpu = min(remaining)
        siblings = cpu_root / f"cpu{cpu}/topology/thread_siblings_list"
        core = parse_cpulist(siblings.read_text()) & remaining
        if cpu not in core:
            raise ValueError(f"CPU {cpu} is absent from its SMT sibling list")
        cores.append(core)
        remaining -= core
    return cores


def partition(cores: list[set[int]], count: int) -> list[set[int]]:
    if not 1 <= count <= len(cores):
        raise ValueError("Instance count must not exceed the available physical cores")
    size, extra = divmod(len(cores), count)
    result = []
    start = 0
    for instance in range(count):
        end = start + size + (instance < extra)
        result.append(set().union(*cores[start:end]))
        start = end
    return result


def cpu_plan(
    allowed: set[int], node_root: Path, cpu_root: Path, instances: int = 0
) -> list[set[int]]:
    nodes = []
    for directory in sorted(
        node_root.glob("node[0-9]*"), key=lambda p: int(p.name[4:])
    ):
        cpus = parse_cpulist((directory / "cpulist").read_text()) & allowed
        if cpus:
            nodes.append(cpus)
    if not nodes:
        nodes = [allowed]
    if set().union(*nodes) != allowed or sum(map(len, nodes)) != len(allowed):
        raise ValueError("CPU NUMA nodes must cover every available CPU exactly once")
    cores_by_node = [physical_cores(cpus, cpu_root) for cpus in nodes]
    if instances > 0:
        return partition([core for cores in cores_by_node for core in cores], instances)
    result = []
    for cores in cores_by_node:
        count = 1 if instances == -1 else (len(cores) + 127) // 128
        result.extend(partition(cores, count))
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--instances", type=int, default=0)
    parser.add_argument(
        "--node-root", type=Path, default=Path("/sys/devices/system/node")
    )
    args = parser.parse_args()
    try:
        plan = cpu_plan(
            os.sched_getaffinity(0),
            args.node_root,
            Path("/sys/devices/system/cpu"),
            args.instances,
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    sys.stdout.write("\n".join(format_cpulist(cpus) for cpus in plan) + "\n")


if __name__ == "__main__":
    main()
