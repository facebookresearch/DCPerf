# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

import pathlib
import subprocess
import tempfile
import unittest
from collections import Counter
from unittest.mock import patch

from cea.chips.benchpress.packages.ucache_bench import affinity


class AffinityTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = pathlib.Path(directory.name)
        self.allowed = set(range(16))
        cpu_root = root / "cpu"
        node_root = root / "node"
        pci_root = root / "pci"
        for cpu in range(16):
            core = cpu % 8
            base = cpu_root / f"cpu{cpu}"
            for name, text in [
                ("topology/thread_siblings_list", f"{core},{core + 8}"),
                ("cache/index3/id", str(core // 2)),
            ]:
                target = base / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
            (base / f"node{core // 4}").mkdir()
        for node, cpus in [(0, "0-3,8-11"), (1, "4-7,12-15")]:
            base = node_root / f"node{node}"
            base.mkdir(parents=True)
            (base / "cpulist").write_text(cpus)
        self.pci_node = pci_root / "0000:81:00.0/numa_node"
        self.pci_node.parent.mkdir(parents=True)
        self.pci_node.write_text("1")
        for name, value in [
            ("CPU_ROOT", cpu_root),
            ("NODE_ROOT", node_root),
            ("PCI_ROOT", pci_root),
        ]:
            patcher = patch.object(affinity, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in [
            patch.object(
                affinity.os, "sched_getaffinity", side_effect=lambda _: self.allowed
            ),
            patch.object(
                affinity.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, "bus-info: 0000:81:00.0\n", ""
                ),
            ),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_irq_cpus_are_local_and_balanced_across_l3(self) -> None:
        cpus = affinity.get_iolocal_cores("eth0", 4)
        self.assertEqual(Counter(cpu % 8 // 2 for cpu in cpus), {2: 2, 3: 2})
        self.assertEqual(len(set(cpus)), 4)
        self.assertCountEqual(cpus, [4, 12, 6, 14])
        self.assertTrue(all(cpu % 8 >= 4 for cpu in cpus))

    def test_unknown_pci_node_uses_allowed_cpus(self) -> None:
        self.pci_node.write_text("-1")
        cpus = affinity.get_iolocal_cores("eth0", 4)
        self.assertEqual(
            Counter(cpu % 8 // 2 for cpu in cpus), {0: 1, 1: 1, 2: 1, 3: 1}
        )

    def test_default_irq_selection_spans_all_nodes_without_pci_lookup(self) -> None:
        self.pci_node.unlink()
        with patch.object(affinity.subprocess, "run") as nic:
            cpus = affinity.get_irq_cores(8)
        self.assertCountEqual(cpus, [0, 8, 2, 10, 4, 12, 6, 14])
        self.assertEqual(Counter(cpu % 8 // 4 for cpu in cpus), {0: 4, 1: 4})
        nic.assert_not_called()

    def test_irq_selection_spreads_across_logical_cpus_in_each_l3(self) -> None:
        cpus = affinity.get_irq_cores(12)
        self.assertEqual(len(set(cpus)), 12)
        self.assertCountEqual(cpus, [0, 1, 8, 2, 3, 10, 4, 5, 12, 6, 7, 14])
        self.assertEqual(
            Counter(cpu % 8 // 2 for cpu in cpus), {0: 3, 1: 3, 2: 3, 3: 3}
        )

    def test_irq_selection_redistributes_when_l3_capacities_differ(self) -> None:
        self.allowed = {0, 8, 2, 3, 10, 11}
        cpus = affinity.get_irq_cores(3)
        self.assertCountEqual(cpus, [0, 8, 2])

    def test_cpl_irq_selection_spreads_32_queues_across_52_cpus(self) -> None:
        self.allowed = set(range(52))
        with patch.object(affinity, "read_l3_id", return_value="0"):
            cpus = affinity.get_irq_cores(32)
        self.assertEqual(
            cpus,
            [
                0,
                1,
                3,
                4,
                6,
                8,
                9,
                11,
                13,
                14,
                16,
                17,
                19,
                21,
                22,
                24,
                26,
                27,
                29,
                30,
                32,
                34,
                35,
                37,
                39,
                40,
                42,
                43,
                45,
                47,
                48,
                50,
            ],
        )

    def test_default_irq_selection_respects_partial_masks(self) -> None:
        self.allowed = {0, 8, 6}
        self.assertCountEqual(affinity.get_irq_cores(128), self.allowed)

    def test_restricted_mask_redistributes_to_nonempty_domains(self) -> None:
        self.allowed = {4, 12, 6}
        cpus = affinity.get_iolocal_cores("eth0", 128)
        self.assertCountEqual(cpus, self.allowed)

    def test_no_allowed_local_cpus_is_reported(self) -> None:
        self.allowed = {0, 8}
        with self.assertRaisesRegex(ValueError, "No allowed CPUs local"):
            affinity.get_iolocal_cores("eth0", 2)

    def test_clients_cover_all_cores_without_sharing_siblings(self) -> None:
        groups = affinity.client_cpu_assignments(4)
        self.assertEqual([len(group) for group in groups], [4] * 4)
        self.assertCountEqual([cpu for group in groups for cpu in group], self.allowed)
        for group in groups:
            self.assertEqual(len({cpu % 8 // 2 for cpu in group}), 1)
            self.assertEqual(len({cpu % 8 for cpu in group}), 2)

    def test_uneven_client_count_balances_physical_cores(self) -> None:
        groups = affinity.client_cpu_assignments(3)
        self.assertCountEqual([len(group) for group in groups], [6, 4, 6])
        self.assertCountEqual([cpu for group in groups for cpu in group], self.allowed)
        for group in groups:
            self.assertEqual(len({cpu % 8 for cpu in group}) * 2, len(group))

    def test_missing_numa_metadata_preserves_smt_groups(self):
        for cpu in self.allowed:
            core = cpu % 8
            (affinity.CPU_ROOT / f"cpu{cpu}" / f"node{core // 4}").rmdir()
        groups = affinity.client_cpu_assignments(2)
        self.assertCountEqual([cpu for group in groups for cpu in group], self.allowed)
        self.assertFalse(
            {cpu % 8 for cpu in groups[0]} & {cpu % 8 for cpu in groups[1]}
        )

    def test_partial_smt_mask_is_respected(self) -> None:
        self.allowed = {0, 1, 8}
        groups = affinity.client_cpu_assignments(2)
        self.assertEqual(groups, [[0, 8], [1]])

    def test_oversubscribed_clients_have_nonempty_masks(self) -> None:
        self.allowed = {0, 8}
        with self.assertLogs(affinity.logger, level="WARNING"):
            groups = affinity.client_cpu_assignments(3)
        self.assertEqual(groups, [[0, 8]] * 3)

    def test_missing_topology_falls_back_to_allowed_cpus(self) -> None:
        with (
            patch.object(affinity, "core_groups", side_effect=FileNotFoundError()),
            self.assertLogs(affinity.logger, level="WARNING"),
        ):
            groups = affinity.client_cpu_assignments(4)
        self.assertCountEqual([cpu for group in groups for cpu in group], self.allowed)
        self.assertEqual([len(group) for group in groups], [4] * 4)
