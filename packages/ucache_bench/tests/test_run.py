# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from cea.chips.benchpress.packages.ucache_bench.run import (
    affinitize_nic,
    ClientSummary,
    CommandResult,
    init_parser,
    parse_client_summary,
    parse_rss_ring_entries,
    run_client,
    run_cmd,
    run_server,
    validate_client_summary,
    validate_executable,
)
from cea.chips.benchpress.packages.ucache_bench.sizing import HardwareTopology


_VALID_OUTPUT: str = """
=== UcacheBench Results ===
WARMUP PHASE:
  Status: ✓ SUCCESS
  Duration: 1.00 seconds
  Operations: 10 (10.0 QPS)
  SET Successes: 10
  SET Errors: 0
  SET Errors (warmup tail): 0
  Success Rate: 100.0%

BENCHMARK PHASE:
  Duration: 2.00 seconds
  Total Operations: 100
  QPS: 50.0

GET Operations: 60
  Hits: 40
  Misses: 19
  Errors: 1
  Hit Ratio: 66.67%

SET Operations: 40
  Successes: 39
  Errors: 1

Latency Percentiles (ms):
  P50: 0.10
  P95: 0.20
  P99: 0.30
  P99.9: 0.40
"""


class CommandResultTest(unittest.TestCase):
    def test_child_return_code_is_propagated(self) -> None:
        result = run_cmd([sys.executable, "-c", "raise SystemExit(7)"])

        self.assertEqual(result.returncode, 7)
        with self.assertRaises(subprocess.CalledProcessError):
            result.check()

    def test_timeout_is_propagated(self) -> None:
        result = run_cmd(
            [sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.05
        )

        self.assertTrue(result.timed_out)
        with self.assertRaises(subprocess.TimeoutExpired):
            result.check()

    def test_dry_run_is_successful(self) -> None:
        result = run_cmd(["not-executed"], for_real=False)

        self.assertEqual(result, CommandResult(["not-executed"], "", 0, False, None))


class ClientSummaryTest(unittest.TestCase):
    def test_server_population_does_not_require_client_set_warmup(self) -> None:
        output = (
            "WARMUP_RESULT reason=server_population resident_keys=84 get_keys=100\n"
            "=== UcacheBench Results ===\n"
            "WARMUP PHASE:\n"
            "  Status: Server populated\n"
            "  Connection activation: 1.017 seconds\n"
            "BENCHMARK PHASE:\n" + _VALID_OUTPUT.split("BENCHMARK PHASE:", 1)[1]
        )
        summary = parse_client_summary(output)
        self.assertEqual(summary.warmup_operations, 0)
        validate_client_summary(summary, require_warmup=True)
        with self.assertRaisesRegex(ValueError, "warmup accounting"):
            parse_client_summary(output.split("\n", 1)[1])
        with self.assertRaisesRegex(ValueError, "did not finish"):
            validate_client_summary(
                replace(summary, server_population=False), require_warmup=True
            )

    def test_refill_responses_are_separate_from_logical_operations(self) -> None:
        output = (
            "OPEN_LOOP_RESULT result=mc_res_stored get=0 direct_set=39 refill_set=19\n"
            + _VALID_OUTPUT.replace("SET Operations: 40", "SET Operations: 59").replace(
                "Successes: 39", "Successes: 58"
            )
        )
        summary = parse_client_summary(output)
        validate_client_summary(summary)
        self.assertEqual(summary.refill_operations, 19)

    def test_valid_summary_passes_structural_validation(self) -> None:
        summary = parse_client_summary(_VALID_OUTPUT)

        validate_client_summary(summary)
        self.assertEqual(summary.total_operations, 100)
        self.assertEqual(summary.get_hits, 40)
        self.assertEqual(summary.set_successes, 39)

    def test_zero_operations_fails(self) -> None:
        summary = ClientSummary(
            warmup_operations=0,
            warmup_set_successes=0,
            warmup_set_errors=0,
            warmup_tail_set_errors=0,
            total_operations=0,
            qps=0.0,
            get_operations=0,
            get_hits=0,
            get_misses=0,
            get_errors=0,
            set_operations=0,
            set_successes=0,
            set_errors=0,
            latencies_ms=(0.0, 0.0, 0.0, 0.0),
        )

        with self.assertRaisesRegex(ValueError, "no operations"):
            validate_client_summary(summary)

    def test_all_error_output_fails(self) -> None:
        summary = ClientSummary(
            warmup_operations=10,
            warmup_set_successes=0,
            warmup_set_errors=10,
            warmup_tail_set_errors=10,
            total_operations=10,
            qps=10.0,
            get_operations=5,
            get_hits=0,
            get_misses=0,
            get_errors=5,
            set_operations=5,
            set_successes=0,
            set_errors=5,
            latencies_ms=(0.0, 0.0, 0.0, 0.0),
        )

        with self.assertRaisesRegex(ValueError, "no successful protocol responses"):
            validate_client_summary(summary)

    def test_inconsistent_warmup_accounting_fails(self) -> None:
        summary = replace(parse_client_summary(_VALID_OUTPUT), warmup_operations=11)

        with self.assertRaisesRegex(ValueError, "warmup SET accounting"):
            validate_client_summary(summary)

    def test_inconsistent_accounting_fails(self) -> None:
        summary = parse_client_summary(_VALID_OUTPUT)
        invalid = replace(summary, total_operations=summary.total_operations + 1)

        with self.assertRaisesRegex(ValueError, "GET and SET totals"):
            validate_client_summary(invalid)

    def test_warmup_accepts_recovered_startup_errors(self) -> None:
        summary = replace(
            parse_client_summary(_VALID_OUTPUT),
            warmup_operations=20,
            warmup_set_errors=10,
            warmup_tail_set_errors=0,
        )

        validate_client_summary(summary, require_warmup=True)

    def test_warmup_rejects_errors_in_final_stable_minute(self) -> None:
        summary = replace(
            parse_client_summary(_VALID_OUTPUT),
            warmup_operations=20,
            warmup_set_errors=10,
            warmup_tail_set_errors=1,
        )

        with self.assertRaisesRegex(ValueError, "did not finish"):
            validate_client_summary(summary, require_warmup=True)


class ParserTest(unittest.TestCase):
    def test_subcommand_is_required(self) -> None:
        with self.assertRaises(SystemExit) as context:
            init_parser().parse_args([])

        self.assertEqual(context.exception.code, 2)

    def test_server_rejects_negative_process_ramp(self) -> None:
        args = init_parser().parse_args(["server", "--process-ramp-seconds=-1"])

        with self.assertRaisesRegex(ValueError, "must be non-negative"):
            run_server(args)

    def test_server_numa_interleave_prefixes_numactl(self) -> None:
        args = init_parser().parse_args(
            ["server", "--server-numa-interleave=1", "--interface-name=lo"]
        )
        result = CommandResult([], "", 0, False, None)
        target = "cea.chips.benchpress.packages.ucache_bench.run.run_cmd"

        with (
            patch(target, return_value=result) as run,
            patch(
                "cea.chips.benchpress.packages.ucache_bench.run.shutil.which",
                return_value="/usr/bin/numactl",
            ),
        ):
            run_server(args)

        command = run.call_args.args[0]
        self.assertEqual(command[:2], ["/usr/bin/numactl", "--interleave=all"])
        self.assertTrue(command[2].endswith("/server/ucachebench_server"))

    def test_server_numa_interleave_requires_numactl(self) -> None:
        args = init_parser().parse_args(
            ["server", "--server-numa-interleave=1", "--interface-name=lo"]
        )

        with (
            patch(
                "cea.chips.benchpress.packages.ucache_bench.run.shutil.which",
                return_value=None,
            ),
            self.assertRaisesRegex(RuntimeError, "requires numactl"),
        ):
            run_server(args)

    def test_process_ramp_requires_admin_coordination(self) -> None:
        args = init_parser().parse_args(
            [
                "client",
                "--server-host=cache.example.com",
                "--process-ramp-seconds=16",
            ]
        )

        with self.assertRaisesRegex(ValueError, "requires --admin-port"):
            run_client(args)

    def test_process_ramp_requires_open_loop(self) -> None:
        args = init_parser().parse_args(
            [
                "client",
                "--server-host=cache.example.com",
                "--admin-port=11213",
                "--process-ramp-seconds=16",
            ]
        )

        with self.assertRaisesRegex(ValueError, "requires --open-loop-qps"):
            run_client(args)

    def test_full_load_stabilization_requires_process_ramp(self) -> None:
        args = init_parser().parse_args(
            ["server", "--full-load-stabilization-seconds=60"]
        )

        with self.assertRaisesRegex(ValueError, "requires --process-ramp-seconds"):
            run_server(args)

    def test_full_load_stabilization_is_forwarded_to_server_binary(self) -> None:
        args = init_parser().parse_args(
            [
                "server",
                "--interface-name=lo",
                "--num-clients=16",
                "--process-ramp-seconds=64",
                "--full-load-stabilization-seconds=60",
            ]
        )
        result = CommandResult([], "", 0, False, None)
        target = "cea.chips.benchpress.packages.ucache_bench.run.run_cmd"

        with patch(target, return_value=result) as run:
            run_server(args)

        command = run.call_args.args[0]
        self.assertIn("--process_ramp_seconds=64", command)
        self.assertIn("--full_load_stabilization_seconds=60", command)

    def test_process_ramp_is_forwarded_to_client_binary(self) -> None:
        args = init_parser().parse_args(
            [
                "client",
                "--server-host=cache.example.com",
                "--admin-port=11213",
                "--process-ramp-seconds=16",
                "--open-loop-qps=1000",
            ]
        )
        result = CommandResult([], "", 0, False, None)
        target = "cea.chips.benchpress.packages.ucache_bench.run.run_cmd"

        with patch(target, return_value=result) as run:
            run_client(args)

        command = run.call_args.args[0]
        self.assertIn("--admin_port=11213", command)
        self.assertIn("--process_ramp_seconds=16", command)

    def test_warmup_cap_keeps_adaptive_ramp_enabled(self) -> None:
        args = init_parser().parse_args(
            [
                "client",
                "--server-host=cache.example.com",
                "--warmup-max-inflight=32",
            ]
        )
        result = CommandResult([], "", 0, False, None)
        target = "cea.chips.benchpress.packages.ucache_bench.run.run_cmd"

        with patch(target, return_value=result) as run:
            run_client(args)

        command = run.call_args.args[0]
        self.assertIn("--warmup_max_inflight=32", command)
        self.assertNotIn("--warmup_adaptive_load=false", command)

    def test_calibration_policy_is_forwarded_to_server(self) -> None:
        module = "cea.chips.benchpress.packages.ucache_bench.run"
        for overrides, expected in (
            ([], "false"),
            (["--cpu-criterion=host"], "true"),
        ):
            args = init_parser().parse_args(
                [
                    "server",
                    "--autosize=1",
                    "--interface-name=lo",
                    "--max-protocol-error-rate=0.01",
                    *overrides,
                ]
            )
            with (
                self.subTest(overrides=overrides),
                patch(
                    f"{module}.runtime.sizing.detect_hardware",
                    return_value=HardwareTopology(64, 32, 64000),
                ),
                patch(
                    f"{module}.run_cmd",
                    return_value=CommandResult([], "", 0, False, None),
                ) as run,
            ):
                run_server(args)
            self.assertIn(f"--calibration_host_cpu={expected}", run.call_args.args[0])
            self.assertIn("--max_protocol_error_rate=0.01", run.call_args.args[0])
            self.assertIn("--cpu_acceptance_target_cpu=0.49", run.call_args.args[0])
            self.assertIn("--cpu_acceptance_max_cpu=0.52", run.call_args.args[0])
            self.assertIn("--calibration_target_cpu=0.495", run.call_args.args[0])
            self.assertIn("--calibration_interval_seconds=60", run.call_args.args[0])
            self.assertIn("--calibration_max_steps=10", run.call_args.args[0])
            self.assertIn("--cpu_acceptance_required=true", run.call_args.args[0])

    def test_perf_timer_never_starts_when_control_startup_fails(self):
        module = "cea.chips.benchpress.packages.ucache_bench.run"
        args = init_parser().parse_args(
            ["server", "--server-warmup=1", "--interface-name=lo", "--real"]
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(f"{module}.UCACHE_BENCH_DIR", directory),
            patch(f"{module}.validate_executable"),
            patch(f"{module}.subprocess.Popen") as process,
            patch(
                f"{module}.runtime.wait_for_control_plane",
                side_effect=RuntimeError("control failed"),
            ),
            patch(f"{module}.threading.Timer") as timer,
            patch.dict("os.environ", {"DCPERF_PERF_RECORD": "1"}),
        ):
            with self.assertRaisesRegex(RuntimeError, "control failed"):
                run_server(args)
        timer.return_value.start.assert_not_called()
        process.return_value.terminate.assert_called_once()

    def test_perf_timer_is_cancelled_when_server_command_raises(self):
        module = "cea.chips.benchpress.packages.ucache_bench.run"
        args = init_parser().parse_args(["server", "--interface-name=lo"])
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(f"{module}.UCACHE_BENCH_DIR", directory),
            patch(f"{module}.run_cmd", side_effect=OSError("exec failed")),
            patch(f"{module}.threading.Timer") as timer,
            patch.dict("os.environ", {"DCPERF_PERF_RECORD": "1"}),
        ):
            with self.assertRaisesRegex(OSError, "exec failed"):
                run_server(args)
        timer.return_value.start.assert_called_once()
        timer.return_value.cancel.assert_called_once()

    def test_fixed_rate_skips_native_calibration_and_cpu_requirement(self) -> None:
        module = "cea.chips.benchpress.packages.ucache_bench.run"
        args = init_parser().parse_args(
            ["server", "--autosize=1", "--interface-name=lo", "--fixed-qps=3200000"]
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(f"{module}.UCACHE_BENCH_DIR", directory),
            patch(
                f"{module}.runtime.sizing.detect_hardware",
                return_value=HardwareTopology(64, 32, 64000),
            ),
            patch(
                f"{module}.run_cmd",
                return_value=CommandResult([], "", 0, False, None),
            ) as run,
        ):
            run_server(args)
        command = run.call_args.args[0]
        self.assertIn("--cpu_acceptance_required=false", command)
        self.assertIn("--cpu_acceptance_target_cpu=0.49", command)
        self.assertIn("--cpu_acceptance_max_cpu=0.52", command)
        self.assertNotIn("--calibration_target_cpu=0.495", command)
        self.assertIn("--full_load_stabilization_seconds=60", command)

    def test_fixed_rate_requires_runtime_client_plan(self) -> None:
        args = init_parser().parse_args(["server", "--fixed-qps=3200000"])
        with self.assertRaisesRegex(ValueError, "requires --autosize=1"):
            run_server(args)

    def test_missing_or_non_executable_binary_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing"
            non_executable = Path(tmp) / "client"
            non_executable.write_text("binary")

            with self.assertRaises(FileNotFoundError):
                validate_executable(missing)
            with self.assertRaises(PermissionError):
                validate_executable(non_executable)


class NicSetupTest(unittest.TestCase):
    def configure(self, current=63, cpus=None, overrides=(), failure=None):
        args = init_parser().parse_args(
            [
                "client",
                "--server-host=cache.example.com",
                "--interface-name=eth1",
                "--real",
                *overrides,
            ]
        )
        channels = (
            "Pre-set maximums:\nCombined: 200\n"
            f"Current hardware settings:\nCombined: {current}\n"
        )
        commands = []

        def execute(command, **kwargs):
            commands.append(command)
            if failure:
                raise failure
            output = channels if command[:2] == ["ethtool", "-l"] else "0: 0 1\n"
            return subprocess.CompletedProcess(command, 0, output, "")

        module = "cea.chips.benchpress.packages.ucache_bench.run"
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(f"{module}.NIC_SETUP_LOCK_PATH", f"{tmp}/nic.lock"),
            patch(
                f"{module}.os.sched_getaffinity", return_value=cpus or set(range(252))
            ),
            patch(f"{module}.subprocess.run", side_effect=execute),
            patch(
                f"{module}.affinity.get_irq_cores",
                side_effect=lambda count: sorted(cpus or set(range(252)))[:count],
            ),
            patch("builtins.print") as output,
        ):
            affinitize_nic(args)
        return commands, output

    def test_lock_symlink_does_not_truncate_target_or_change_nic(self):
        module = "cea.chips.benchpress.packages.ucache_bench.run"
        args = init_parser().parse_args(
            [
                "client",
                "--server-host=cache.example.com",
                "--interface-name=eth1",
                "--nic-channel-ratio=1",
                "--real",
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            victim = root / "victim"
            victim.write_text("preserve")
            lock = root / "nic.lock"
            lock.symlink_to(victim)
            with (
                patch(f"{module}.NIC_SETUP_LOCK_PATH", str(lock)),
                patch(f"{module}.subprocess.run") as command,
                patch("builtins.print") as output,
            ):
                affinitize_nic(args)
            self.assertEqual(victim.read_text(), "preserve")
            command.assert_not_called()
            self.assertTrue(any("Warning:" in str(c) for c in output.call_args_list))

    def test_channel_count_rounds_after_nic_maximum_and_scopes_interface(self):
        commands, _ = self.configure()
        self.assertIn(["ethtool", "-L", "eth1", "combined", "128"], commands)
        command = next(command for command in commands if "--xps" in command)
        self.assertEqual(command[command.index("--interface") + 1], "eth1")
        self.assertEqual(
            command[command.index("--cpus") + 1 :], list(map(str, range(128)))
        )

    def test_matching_channel_count_skips_link_reconfiguration(self):
        commands, _ = self.configure(current=128)
        self.assertFalse(any(command[:2] == ["ethtool", "-L"] for command in commands))
        self.assertIn(["ethtool", "-x", "eth1"], commands)

    def test_missing_tools_warn_and_continue(self):
        commands, output = self.configure(failure=FileNotFoundError("missing tool"))
        self.assertTrue(any("--xps" in command for command in commands))
        self.assertIn(["ethtool", "-x", "eth1"], commands)
        self.assertTrue(any("Warning:" in str(call) for call in output.call_args_list))

    def test_hard_binding_uses_separate_allowed_cpu_ids(self):
        commands, _ = self.configure(cpus={2, 4, 6, 8}, overrides=["--hard-binding=1"])
        command = next(command for command in commands if "--xps" in command)
        self.assertEqual(command[command.index("--cpus") + 1 :], ["2", "4", "6", "8"])

    def test_io_local_selection_is_passed_as_explicit_irq_cpus(self):
        module = "cea.chips.benchpress.packages.ucache_bench.run"
        with patch(
            f"{module}.affinity.get_iolocal_cores", return_value=[4, 12, 6, 14]
        ) as select:
            commands, _ = self.configure(overrides=["--affinitize-iolocal-cores=1"])
        select.assert_called_once_with("eth1", 128)
        command = next(command for command in commands if "--xps" in command)
        self.assertEqual(command[command.index("--cpus") + 1 :], ["4", "12", "6", "14"])

    def test_io_local_selection_failure_warns_and_preserves_diagnostics(self):
        module = "cea.chips.benchpress.packages.ucache_bench.run"
        with patch(
            f"{module}.affinity.get_iolocal_cores",
            side_effect=ValueError("No local CPUs"),
        ):
            commands, output = self.configure(
                overrides=["--affinitize-iolocal-cores=1"]
            )
        self.assertFalse(any("--xps" in command for command in commands))
        self.assertIn(["ethtool", "-x", "eth1"], commands)
        self.assertTrue(any("Warning:" in str(call) for call in output.call_args_list))

    def test_default_irq_policy_does_not_resolve_io_local_node(self):
        module = "cea.chips.benchpress.packages.ucache_bench.run"
        with patch(f"{module}.affinity.get_iolocal_cores") as local:
            commands, _ = self.configure()
        local.assert_not_called()
        self.assertTrue(any("--cpus" in command for command in commands))
        server = init_parser().parse_args(["server"])
        self.assertEqual(server.affinitize_iolocal_cores, 0)

    def test_dry_run_does_not_change_nic(self):
        args = init_parser().parse_args(["client", "--server-host=cache.example.com"])
        with patch(
            "cea.chips.benchpress.packages.ucache_bench.run.subprocess.run"
        ) as run:
            affinitize_nic(args)
        run.assert_not_called()

    def test_rss_diagnostics_detect_overrepresented_ring(self):
        entries = parse_rss_ring_entries(
            "RSS table:\n0: 0 1 2 3\n4: 4 5 6 0\nRSS hash key:\n75:d7:bd:e5\n"
        )
        self.assertEqual(entries, {0: 2, 1: 1, 2: 1, 3: 1, 4: 1, 5: 1, 6: 1})
