#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

"""Pick CPUs for a NIC's channels from the NUMA node local to the NIC.

The CPUs are split evenly across the node's L3 groups. Within an L3 group they
go to cores spaced evenly over the group, using every SMT thread of a chosen
core, so with SMT each chosen core takes two channels.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable, Sequence

import args_utils

SYSFS_CPU = "/sys/devices/system/cpu"
SYSFS_NODE = "/sys/devices/system/node"
SYSFS_PCI = "/sys/bus/pci/devices"


def _read(path: str) -> str:
    with open(path) as f:
        return f.read().strip()


def get_pci_bdf(interface_name: str) -> str:
    """Return the PCI BDF (e.g. "0000:81:00.0") from `ethtool -i`."""
    result = subprocess.run(
        ["ethtool", "-i", interface_name], capture_output=True, text=True
    )
    for line in result.stdout.splitlines():
        if line.startswith("bus-info:"):
            bdf = line.split(":", 1)[1].strip()
            if bdf:
                return bdf
    raise RuntimeError(f"Could not determine PCI BDF for interface {interface_name}")


def get_numa_node_cpus(pci_bdf: str) -> list[int]:
    """Return the CPUs of the device's NUMA node, or all online CPUs if the
    device reports no node."""
    node = int(_read(f"{SYSFS_PCI}/{pci_bdf}/numa_node"))
    path = f"{SYSFS_NODE}/node{node}/cpulist" if node >= 0 else f"{SYSFS_CPU}/online"
    return args_utils.expand_cpu_list(_read(path))


def read_l3_id(cpu: int) -> str | None:
    try:
        return _read(f"{SYSFS_CPU}/cpu{cpu}/cache/index3/id")
    except OSError:
        return None


def read_thread_siblings(cpu: int) -> list[int]:
    siblings = _read(f"{SYSFS_CPU}/cpu{cpu}/topology/thread_siblings_list")
    return args_utils.expand_cpu_list(siblings)


def group_by_l3(
    cpus: Iterable[int], l3_id_of: Callable[[int], str | None] = read_l3_id
) -> list[list[int]]:
    """Group CPUs by L3 cache, ordered by each group's lowest CPU."""
    groups: dict[str | None, list[int]] = {}
    for cpu in sorted(cpus):
        groups.setdefault(l3_id_of(cpu), []).append(cpu)
    return list(groups.values())


def split_evenly(total: int, n_groups: int) -> list[int]:
    """Split `total` into `n_groups` counts differing by at most 1, with the
    larger counts spaced evenly over the groups."""
    base, extra = divmod(total, n_groups)
    larger = {i * n_groups // extra for i in range(extra)}
    return [base + (1 if g in larger else 0) for g in range(n_groups)]


def group_by_core(
    cpus: Iterable[int],
    siblings_of: Callable[[int], list[int]] = read_thread_siblings,
) -> list[list[int]]:
    """Group CPUs into physical cores, each a sorted list of its threads,
    ordered by each core's lowest CPU."""
    cpus = set(cpus)
    cores: dict[int, list[int]] = {}
    for cpu in sorted(cpus):
        threads = sorted(set(siblings_of(cpu)) & cpus)
        cores.setdefault(threads[0], threads)
    return list(cores.values())


def spread_in_l3(
    l3_cpus: Sequence[int],
    count: int,
    siblings_of: Callable[[int], list[int]] = read_thread_siblings,
) -> list[int]:
    """Return `count` CPUs of an L3 group: all SMT threads of as few cores as
    needed, with the cores spaced evenly over the group."""
    cores = group_by_core(l3_cpus, siblings_of)
    count = min(count, len(l3_cpus))
    threads_per_core = max(len(core) for core in cores)
    n_cores = -(-count // threads_per_core)
    while True:
        chosen = args_utils.evenly_spaced_cpus(range(len(cores)), n_cores)
        cpus = [cpu for i in chosen for cpu in cores[i]]
        # More cores are needed only if some threads are offline.
        if len(cpus) >= count:
            return cpus[:count]
        n_cores += 1


def get_iolocal_cores(interface_name: str, n_cpus: int) -> list[int]:
    """Return up to `n_cpus` CPUs of the NUMA node local to the NIC, split
    evenly across its L3 groups and spread evenly within each group."""
    groups = group_by_l3(get_numa_node_cpus(get_pci_bdf(interface_name)))
    counts = split_evenly(n_cpus, len(groups))
    return [
        cpu
        for group, count in zip(groups, counts)
        for cpu in spread_in_l3(group, count)
    ]
