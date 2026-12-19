#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

"""Exercise GAPBS memory placement with a temporary CPU topology."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parents[1] / "run-gapbs-multi.sh"


class NumaPlacementTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gapbs-numa-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sysfs = self.root / "sysfs"
        self.calls = self.root / "calls"
        self.results = self.root / "results"

        source = RUNNER.read_text()
        self.assertIn("/sys/devices/system/cpu", source)
        self.runner = self.root / "run-gapbs-multi.sh"
        self.runner.write_text(source.replace("/sys/devices/system/cpu", str(self.sysfs)))
        self.runner.chmod(0o755)
        self._write_executable("bc", "#!/bin/sh\nexit 0\n", self.root)
        (self.root / "graph.sg").touch()

        self.bin = self.root / "bin"
        self.bin.mkdir()
        self._write_executable(
            "id", '#!/bin/sh\nif [ "$1" = "-u" ]; then echo 0; else /usr/bin/id "$@"; fi\n'
        )
        self._write_executable(
            "systemd-run",
            '#!/bin/sh\nprintf "systemd-run %s\\n" "$*" >> "$CALLS"\n'
            'echo "Average Time: 1.000000"\n',
        )
        self._write_executable(
            "systemctl", '#!/bin/sh\nprintf "systemctl %s\\n" "$*" >> "$CALLS"\n'
        )
        self._write_executable(
            "taskset",
            '#!/bin/sh\nprintf "taskset %s\\n" "$*" >> "$CALLS"\n'
            'echo "Average Time: 1.000000"\n',
        )

        for cpu in range(4):
            topology = self.sysfs / f"cpu{cpu}" / "topology"
            topology.mkdir(parents=True)
            (topology / "thread_siblings_list").write_text(f"{cpu}\n")
            self._set_nodes(cpu, cpu // 2)

    def _write_executable(self, name, content, directory=None):
        path = (directory or self.bin) / name
        path.write_text(content)
        path.chmod(0o755)

    def _set_nodes(self, cpu, *nodes):
        cpu_dir = self.sysfs / f"cpu{cpu}"
        for path in cpu_dir.glob("node[0-9]*"):
            path.rmdir()
        for node in nodes:
            (cpu_dir / f"node{node}").mkdir()

    def _run(self, *extra):
        self.calls.write_text("")
        env = os.environ.copy()
        env["PATH"] = f'{self.bin}:{env["PATH"]}'
        env["CALLS"] = str(self.calls)
        args = [
            str(self.runner), "-n", "2", "-b", "bc",
            "-f", str(self.root / "graph.sg"), "-c", "2",
            "--core-stride", "2", "-T", "2",
            "--result-dir", str(self.results), *extra,
        ]
        result = subprocess.run(args, env=env, text=True, capture_output=True, check=False)
        return result, self.calls.read_text().splitlines()

    def _assert_preflight_failure(self, expected):
        self.results.mkdir()
        marker = self.results / "prior-result"
        marker.write_text("keep me")
        result, calls = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(expected, result.stderr)
        self.assertEqual(marker.read_text(), "keep me")
        self.assertEqual(calls, [])

    def test_automatic_nodes_follow_active_cpus(self):
        result, calls = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        scopes = [call for call in calls if call.startswith("systemd-run")]
        self.assertEqual(len(scopes), 2)
        self.assertIn("AllowedMemoryNodes=0", scopes[0])
        self.assertIn("AllowedMemoryNodes=1", scopes[1])

    def test_missing_node_preserves_prior_results(self):
        self._set_nodes(0)
        self._assert_preflight_failure("CPU 0 has no unique NUMA node")

    def test_multiple_nodes_preserves_prior_results(self):
        self._set_nodes(0, 0, 1)
        self._assert_preflight_failure("CPU 0 has no unique NUMA node")

    def test_cross_node_second_instance_does_not_launch_first(self):
        self._set_nodes(3, 0)
        self._assert_preflight_failure("instance 1 active CPUs span NUMA nodes")

    def test_explicit_nodes_override_automatic_placement(self):
        self._set_nodes(3, 0)
        result, calls = self._run("--mem-nodes", "0,1")
        self.assertEqual(result.returncode, 0, result.stderr)
        scopes = [call for call in calls if call.startswith("systemd-run")]
        self.assertEqual(len(scopes), 2)
        self.assertTrue(all("AllowedMemoryNodes=0,1" in call for call in scopes))

    def test_taskset_mode_ignores_memory_nodes(self):
        self._set_nodes(3, 0)
        result, calls = self._run("--no-cgroup")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sum(call.startswith("taskset") for call in calls), 2)
        self.assertFalse(any("AllowedMemoryNodes" in call for call in calls))


if __name__ == "__main__":
    unittest.main()
