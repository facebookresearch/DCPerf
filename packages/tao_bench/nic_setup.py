#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

"""Set a NIC's channel count and pin its IRQs for TaoBench servers.

The NIC is shared by every server instance, so run_autoscale configures it once
before starting them; a standalone server configures it itself.
"""

from __future__ import annotations

import argparse
import os
import subprocess

import args_utils
from iolocal_cores import get_iolocal_cores


def _read_combined_channels(interface_name: str, section: str) -> int | None:
    """Return the combined channel count listed under `section` of
    `ethtool -l`, or None if the NIC does not report one."""
    result = subprocess.run(
        ["ethtool", "-l", interface_name], capture_output=True, text=True
    )
    in_section = False
    for line in result.stdout.splitlines():
        key, _, value = line.partition(":")
        if not value.strip():
            in_section = key.strip() == section
        elif in_section and key.strip() == "Combined" and value.strip().isdigit():
            return int(value)
    return None


def get_max_combined_channels(interface_name: str) -> int | None:
    return _read_combined_channels(interface_name, "Pre-set maximums")


def get_current_combined_channels(interface_name: str) -> int | None:
    return _read_combined_channels(interface_name, "Current hardware settings")


def get_channel_count(interface_name: str, n_cpus: int, ratio: float) -> int:
    """Return `n_cpus * ratio` channels, capped at the NIC's maximum."""
    n_channels = max(int(n_cpus * ratio), 1)
    max_channels = get_max_combined_channels(interface_name)
    if max_channels is not None:
        n_channels = min(n_channels, max_channels)
    return n_channels


def irq_affinity_args(args: argparse.Namespace, n_channels: int) -> list[str]:
    """Return the affinitize_nic arguments that choose the IRQ CPUs."""
    all_nodes = ["-A", "all-nodes", "--max-cpus", str(n_channels)]
    if args.irq_spread_all_cpus:
        cpus = args_utils.evenly_spaced_cpus(os.sched_getaffinity(0), n_channels)
    elif args.hard_binding:
        cpus = list(range(n_channels))
    elif args.affinitize_iolocal_cores:
        try:
            cpus = get_iolocal_cores(args.interface_name, n_channels)
        except (OSError, RuntimeError, ValueError) as e:
            print(f"WARNING: no io-local CPUs ({e}); spreading IRQs over all nodes")
            return all_nodes
    else:
        return all_nodes
    return ["--cpus"] + [str(c) for c in cpus]


def _run(cmd: list[str]) -> None:
    print(" ".join(cmd))
    try:
        result = subprocess.run(cmd)
    except OSError as e:
        print(f"WARNING: could not run {cmd[0]}: {e}")
        return
    if result.returncode != 0:
        print(f"WARNING: {cmd[0]} exited with status {result.returncode}")


def configure_nic(args: argparse.Namespace, n_channels: int) -> int:
    """Set the NIC's combined channel count and pin its IRQs. Return the
    channel count the NIC reports afterwards."""
    _run(["ethtool", "-L", args.interface_name, "combined", str(n_channels)])
    try:
        affinity = irq_affinity_args(args, n_channels)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"WARNING: not pinning NIC IRQs: {e}")
    else:
        _run(
            [args_utils.get_affinitize_nic_path(), "-i", args.interface_name]
            + ["-f", "-a", "--xps"]
            + affinity
        )
    current = get_current_combined_channels(args.interface_name)
    if current is None:
        return n_channels
    if current != n_channels:
        print(f"WARNING: asked for {n_channels} NIC channels, NIC has {current}")
    return current
