# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

import tempfile
import unittest
from pathlib import Path

from packages.feedsim.feedsim_cpu_plan import cpu_plan, format_cpulist, parse_cpulist


class FeedsimCpuPlanTest(unittest.TestCase):
    def plan(self, nodes, siblings, instances=0, allowed=None):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for node, cpus in nodes.items():
                directory = root / "nodes" / f"node{node}"
                directory.mkdir(parents=True)
                (directory / "cpulist").write_text(",".join(map(str, sorted(cpus))))
            all_cpus = set().union(*siblings)
            for core in siblings:
                for cpu in core:
                    directory = root / "cpus" / f"cpu{cpu}" / "topology"
                    directory.mkdir(parents=True)
                    (directory / "thread_siblings_list").write_text(
                        ",".join(map(str, sorted(core)))
                    )
            return cpu_plan(
                all_cpus if allowed is None else allowed,
                root / "nodes",
                root / "cpus",
                instances,
            )

    def test_128_physical_core_boundary_with_smt(self):
        for count, expected in [
            (26, 1),
            (36, 1),
            (88, 1),
            (126, 1),
            (128, 1),
            (129, 2),
            (248, 2),
            (257, 3),
        ]:
            with self.subTest(count=count):
                siblings = [{cpu, cpu + count} for cpu in range(count)]
                cpus = set(range(2 * count))
                result = self.plan({0: cpus}, siblings)
                self.assertEqual(len(result), expected)
                self.assertEqual(set().union(*result), cpus)
                self.assertEqual(sum(map(len, result)), len(cpus))
                for core in siblings:
                    self.assertEqual(sum(core <= instance for instance in result), 1)
                self.assertLessEqual(max(map(len, result)), 256)

    def test_asymmetric_nodes_each_have_independent_instances(self):
        nodes = {0: set(range(129)), 3: set(range(129, 193)), 7: set()}
        result = self.plan(nodes, [{cpu} for cpu in range(193)])
        self.assertEqual([len(cpus) for cpus in result], [65, 64, 64])
        self.assertTrue(all(cpus <= nodes[0] for cpus in result[:2]))
        self.assertEqual(result[2], nodes[3])

    def test_nps2_has_one_instance_per_cpu_node(self):
        nodes = {0: set(range(124)), 1: set(range(124, 248))}
        self.assertEqual(
            self.plan(nodes, [{cpu} for cpu in range(248)]), list(nodes.values())
        )

    def test_affinity_filters_nodes_and_keeps_sparse_siblings(self):
        nodes = {0: {2, 6, 20, 24}, 4: {8, 30}, 9: set()}
        result = self.plan(nodes, [{2, 20}, {6, 24}, {8, 30}], allowed={2, 20, 24})
        self.assertEqual(result, [{2, 20, 24}])
        self.assertEqual(format_cpulist(result[0]), "2,20,24")

    def test_minus_one_retains_one_instance_per_node(self):
        nodes = {0: set(range(300)), 2: {400}}
        self.assertEqual(
            self.plan(nodes, [{cpu} for cpu in range(300)] + [{400}], -1),
            list(nodes.values()),
        )

    def test_explicit_count_keeps_siblings_and_uses_all_cpus(self):
        siblings = [{0, 8}, {2, 10}, {4, 12}, {6, 14}]
        nodes = {0: {0, 2, 8, 10}, 1: {4, 6, 12, 14}}
        self.assertEqual(self.plan(nodes, siblings, 1), [set().union(*siblings)])
        self.assertEqual(
            self.plan(nodes, siblings, 3), [{0, 2, 8, 10}, {4, 12}, {6, 14}]
        )
        with self.assertRaises(ValueError):
            self.plan(nodes, siblings, 5)

    def test_without_numa_metadata_uses_available_cpus(self):
        self.assertEqual(self.plan({}, [{3, 9}, {7, 13}]), [{3, 7, 9, 13}])

    def test_cpulist_roundtrip(self):
        cpus = {0, 1, 2, 4, 7, 8}
        self.assertEqual(format_cpulist(cpus), "0-2,4,7-8")
        self.assertEqual(parse_cpulist("0-2,4,7-8\n"), cpus)
