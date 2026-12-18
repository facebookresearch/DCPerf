# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

from __future__ import annotations

import logging
import os
import pathlib
import subprocess
from collections.abc import Iterable, Sequence

CPU_ROOT = pathlib.Path("/sys/devices/system/cpu")
NODE_ROOT = pathlib.Path("/sys/devices/system/node")
PCI_ROOT = pathlib.Path("/sys/bus/pci/devices")
logger: logging.Logger = logging.getLogger(__name__)


def expand_cpu_list(value: str) -> list[int]:
    cpus = set()
    for part in value.strip().split(","):
        if not part:
            continue
        limits = part.split("-")
        start = int(limits[0])
        end = int(limits[-1])
        if start < 0 or end < start or len(limits) > 2:
            raise ValueError(f"Invalid CPU range: {part}")
        cpus.update(range(start, end + 1))
    return sorted(cpus)


def split_evenly(total: int, groups: int) -> list[int]:
    base, extra = divmod(total, groups)
    larger = {i * groups // extra for i in range(extra)}
    return [base + (i in larger) for i in range(groups)]


def evenly_spaced(items: Sequence[int], count: int) -> list[int]:
    return [items[i * len(items) // count] for i in range(count)]


def read_l3_id(cpu: int) -> str | None:
    try:
        return (CPU_ROOT / f"cpu{cpu}/cache/index3/id").read_text().strip()
    except OSError:
        return None


def core_groups(cpus: Iterable[int]) -> list[list[int]]:
    allowed = set(cpus)
    groups = {}
    for cpu in sorted(allowed):
        siblings = expand_cpu_list(
            (CPU_ROOT / f"cpu{cpu}/topology/thread_siblings_list").read_text()
        )
        threads = sorted(set(siblings) & allowed)
        groups.setdefault(threads[0], threads)
    return list(groups.values())


def _balanced_counts(capacities: Sequence[int], count: int) -> list[int]:
    counts = [
        min(n, size)
        for n, size in zip(split_evenly(count, len(capacities)), capacities)
    ]
    while sum(counts) < count:
        i = min(
            (i for i, size in enumerate(capacities) if counts[i] < size),
            key=lambda i: (counts[i], i),
        )
        counts[i] += 1
    return counts


def _select_irq_cores(allowed: Iterable[int], count: int) -> list[int]:
    groups: dict[str | None, list[int]] = {}
    for cpu in sorted(allowed):
        groups.setdefault(read_l3_id(cpu), []).append(cpu)
    if not groups:
        raise ValueError("No allowed CPUs for NIC IRQs")
    l3_groups = list(groups.values())
    count = min(count, sum(map(len, l3_groups)))
    counts = _balanced_counts([len(g) for g in l3_groups], count)
    return [
        cpu
        for group, n in zip(l3_groups, counts)
        if n
        for cpu in evenly_spaced(group, n)
    ]


def get_irq_cores(count: int) -> list[int]:
    """Select logical CPUs evenly within balanced allowed L3 groups."""
    return _select_irq_cores(os.sched_getaffinity(0), count)


def get_iolocal_cores(interface: str, count: int) -> list[int]:
    """Select IRQ CPUs from the NIC-local NUMA node, balanced across L3 groups."""
    result = subprocess.run(
        ["ethtool", "-i", interface], capture_output=True, text=True, check=True
    )
    bdf = next(
        (
            line.split(":", 1)[1].strip()
            for line in result.stdout.splitlines()
            if line.startswith("bus-info:")
        ),
        "",
    )
    if not bdf or "/" in bdf:
        raise ValueError(f"Cannot determine PCI device for {interface}")
    node = int((PCI_ROOT / bdf / "numa_node").read_text())
    allowed = set(os.sched_getaffinity(0))
    if node >= 0:
        allowed &= set(expand_cpu_list((NODE_ROOT / f"node{node}/cpulist").read_text()))
    if not allowed:
        raise ValueError(f"No allowed CPUs local to {interface}")
    return _select_irq_cores(allowed, count)


def client_cpu_assignments(processes: int) -> list[list[int]]:
    """Divide allowed physical cores among processes, preserving SMT siblings."""
    if processes <= 0:
        raise ValueError("Client process count must be positive")
    allowed = sorted(os.sched_getaffinity(0))
    if not allowed:
        raise ValueError("Client CPU affinity is empty")
    try:
        cores = core_groups(allowed)
    except (OSError, ValueError) as error:
        logger.warning("Cannot read client SMT topology: %s", error)
        cores = [[cpu] for cpu in allowed]

    def locality(core: list[int]) -> tuple[int, int, int]:
        cpu = core[0]
        try:
            node = next(
                (
                    int(p.name[4:])
                    for p in (CPU_ROOT / f"cpu{cpu}").iterdir()
                    if p.name.startswith("node") and p.name[4:].isdigit()
                ),
                0,
            )
            return node, int(read_l3_id(cpu) or 0), cpu
        except (OSError, ValueError) as error:
            logger.warning("Cannot read client CPU locality: %s", error)
            return 0, 0, cpu

    cores.sort(key=locality)
    if processes > len(cores):
        logger.warning(
            "%s client processes share %s CPU core groups", processes, len(cores)
        )
        return [cores[i % len(cores)] for i in range(processes)]
    assignments = []
    offset = 0
    for count in split_evenly(len(cores), processes):
        assignments.append(
            sorted(cpu for core in cores[offset : offset + count] for cpu in core)
        )
        offset += count
    return assignments
