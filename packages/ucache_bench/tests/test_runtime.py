# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

from __future__ import annotations

import argparse
import errno
import json
import os
import pathlib
import shlex
import signal
import socket
import socketserver
import sys
import tempfile
import threading
import unittest
from unittest.mock import call, MagicMock, patch

from cea.chips.benchpress.packages.ucache_bench import runtime
from cea.chips.benchpress.packages.ucache_bench.run import init_parser
from cea.chips.benchpress.packages.ucache_bench.runtime import (
    client_health,
    resolve_server,
    source_addresses,
    wait_for_source_addresses,
)
from cea.chips.benchpress.packages.ucache_bench.sizing import (
    calculate_cache_mib,
    calculate_hash_power,
    HardwareTopology,
)


class ClientInstructionsTest(unittest.TestCase):
    def test_entrypoint_selection_in_benchmark_root(self):
        for files, expected in (
            (("benchpress",), "./benchpress"),
            (("benchpress_cli.py",), "./benchpress_cli.py"),
            (("benchpress", "benchpress_cli.py"), "./benchpress"),
            ((), "./benchpress_cli.py"),
        ):
            with self.subTest(files=files), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                for name in files:
                    (root / name).touch()
                if "benchpress" not in files:
                    (root / "benchpress").mkdir()
                args = init_parser().parse_args(["server", "--num-client-hosts=2"])
                with (
                    patch.dict(os.environ, {"BENCHPRESS_ROOT": str(root)}),
                    patch.object(
                        runtime.socket, "getfqdn", return_value="server.example"
                    ),
                ):
                    runtime.write_instructions(args, root / "artifacts")
                lines = (
                    (root / "artifacts/client_instructions.txt")
                    .read_text()
                    .splitlines()
                )
                command = shlex.split(lines[2])
                self.assertEqual(expected, command[0])
                self.assertEqual(
                    ["run", "ucache_bench_memory", "-r", "client", "-i"], command[1:6]
                )
                self.assertEqual(
                    {
                        "server_host": "server.example",
                        "server_port": args.port,
                        "admin_port": args.admin_port,
                        "autosize_client": 1,
                    },
                    json.loads(command[6]),
                )
                self.assertIn("EACH of 2", lines[1])

    def test_current_directory_is_used_without_root_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / "benchpress").touch()
            args = init_parser().parse_args(["server"])
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(runtime.os, "getcwd", return_value=str(root)),
            ):
                runtime.write_instructions(args, root / "artifacts")
            instructions = (root / "artifacts/client_instructions.txt").read_text()
            self.assertIn("./benchpress run ucache_bench_memory", instructions)


class ServerGroupBindTest(unittest.TestCase):
    def test_coordinator_enables_socket_address_reuse(self):
        with runtime.ServerGroupService(0, runtime.ServerGroupState({})) as service:
            self.assertEqual(
                1, service.socket.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR)
            )

    def test_busy_port_recovers_with_exponential_backoff(self):
        with (
            patch.object(
                socketserver.TCPServer,
                "server_bind",
                side_effect=[OSError(errno.EADDRINUSE, "busy")] * 2 + [None],
            ) as bind,
            patch.object(socketserver.TCPServer, "server_activate"),
            patch.object(runtime.time, "sleep") as sleep,
        ):
            with runtime.ServerGroupService(0, runtime.ServerGroupState({})):
                self.assertEqual(3, bind.call_count)
            self.assertEqual([call(1), call(2)], sleep.call_args_list)

    def test_busy_port_fails_after_five_retries(self):
        error = OSError(errno.EADDRINUSE, "busy")
        with (
            patch.object(
                socketserver.TCPServer, "server_bind", side_effect=error
            ) as bind,
            patch.object(runtime.time, "sleep") as sleep,
        ):
            with self.assertRaises(OSError) as raised:
                runtime.ServerGroupService(0, runtime.ServerGroupState({}))
            self.assertIs(error, raised.exception)
            self.assertEqual(6, bind.call_count)
            self.assertEqual(
                [call(1), call(2), call(4), call(8), call(16)], sleep.call_args_list
            )

    def test_non_busy_bind_error_fails_without_retry(self):
        error = OSError(errno.EACCES, "denied")
        with (
            patch.object(
                socketserver.TCPServer, "server_bind", side_effect=error
            ) as bind,
            patch.object(runtime.time, "sleep") as sleep,
        ):
            with self.assertRaises(OSError) as raised:
                runtime.ServerGroupService(0, runtime.ServerGroupState({}))
            self.assertIs(error, raised.exception)
            self.assertEqual(1, bind.call_count)
            sleep.assert_not_called()


class MeasurementShutdownTest(unittest.TestCase):
    OUTPUT = """[AdminServer] MEASUREMENT_WINDOW wall_start_ns=1000000000 wall_end_ns=241000000000 duration_seconds=240
CPU_ACCEPTANCE_RESULT criterion=process_cpu cpu=0.50 min_cpu=0.49 max_cpu=0.52 required=true in_range=true passed=true
UCACHEBENCH SERVER RESULTS
Performance:
  QPS: 1000.0
BENCHMARK_MEASUREMENT_COMPLETE duration_seconds=240 expected_clients=16 completed_clients=16
THRIFT_SHUTDOWN_START
"""

    def test_complete_measurement_survives_shutdown_abort(self):
        result = runtime.server_measurement_result(self.OUTPUT, -6, 240, 16)
        self.assertTrue(result["measurement_complete"])
        self.assertTrue(result["shutdown"]["warning"])
        self.assertEqual(-6, result["shutdown"]["exit_code"])

    def test_shutdown_failure_without_client_completion_is_not_a_warning(self):
        result = runtime.server_measurement_result(
            self.OUTPUT.replace("completed_clients=16", "completed_clients=15"),
            -6,
            240,
            16,
        )
        self.assertFalse(result["measurement_complete"])
        self.assertFalse(result["shutdown"]["warning"])

    def test_short_window_cannot_be_accepted_after_shutdown(self):
        result = runtime.server_measurement_result(
            self.OUTPUT.replace("241000000000", "240000000000"),
            -6,
            240,
            16,
        )
        self.assertFalse(result["measurement_complete"])

    def test_crash_before_shutdown_is_not_a_shutdown_warning(self):
        result = runtime.server_measurement_result(
            self.OUTPUT.replace("THRIFT_SHUTDOWN_START\n", ""),
            -6,
            240,
            16,
        )
        self.assertFalse(result["shutdown"]["warning"])

    def test_persists_exact_window_and_native_exit(self):
        result = runtime.server_measurement_result(self.OUTPUT, -6, 240, 16)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            runtime.write_measurement_artifacts(path, result)
            saved = json.loads((path / "server-result.json").read_text())
            self.assertEqual(-6, saved["shutdown"]["exit_code"])
            lines = (path / "breakdown.csv").read_text().splitlines()
            self.assertEqual(3, len(lines))
            self.assertTrue(lines[1].startswith("main_benchmark,start,"))
            self.assertTrue(lines[2].startswith("main_benchmark,end,"))

    def test_success_records_shutdown_duration(self):
        result = runtime.server_measurement_result(
            self.OUTPUT + "THRIFT_SHUTDOWN_COMPLETE duration_seconds=0.125\n",
            0,
            240,
            16,
        )
        self.assertFalse(result["shutdown"]["warning"])
        self.assertEqual(0.125, result["shutdown"]["duration_seconds"])


class RuntimeSizingTest(unittest.TestCase):
    def resolve(self, topology, overrides=()):
        args = init_parser().parse_args(
            ["server", "--autosize=1", "--memory-mb=0", "--hash-power=0", *overrides]
        )
        with patch(
            "cea.chips.benchpress.packages.ucache_bench.runtime.sizing.detect_hardware",
            return_value=topology,
        ):
            result = resolve_server(args)
        return args, result

    def test_resources_use_visible_host_topology(self):
        topology = HardwareTopology(252, 126, 320000)
        args, result = self.resolve(topology)
        self.assertEqual(args.memory_mb, calculate_cache_mib(topology.memory_mib))
        self.assertEqual(args.hash_power, calculate_hash_power(args.memory_mb))
        self.assertEqual(args.rpc_io_threads, topology.logical_cpus)
        self.assertEqual(result["client_plan"]["params"]["key_count"], 174_701_491)
        self.assertEqual(result["server"]["target_hit_ratio"], 0.84)

    def test_resource_validation_includes_lock_power_and_shards(self):
        for override in ("--hashtable-lock-power=-3", "--cachelib-num-shards=-1"):
            with (
                self.subTest(override=override),
                self.assertRaisesRegex(ValueError, "non-negative"),
            ):
                self.resolve(HardwareTopology(52, 26, 65536), [override])

    def test_explicit_client_shape_is_not_silently_rounded(self):
        for overrides, message in (
            (
                ["--client-processes=10", "--num-client-hosts=4", "--num-clients=10"],
                "client-processes must divide",
            ),
            (
                [
                    "--client-processes=10",
                    "--num-client-hosts=2",
                    "--client-proxies=8",
                    "--total-connections=101",
                ],
                "total-connections must divide",
            ),
        ):
            with (
                self.subTest(overrides=overrides),
                self.assertRaisesRegex(ValueError, message),
            ):
                self.resolve(HardwareTopology(52, 26, 65536), overrides)
        args, result = self.resolve(HardwareTopology(52, 26, 65536))
        plan = result["client_plan"]
        self.assertEqual(args.client_processes, args.num_clients)
        self.assertEqual(args.client_proxies, plan["params"]["num_proxies"])
        self.assertEqual(
            args.total_connections,
            args.num_clients
            * args.client_proxies
            * (plan["params"]["additional_fanout"] + 1),
        )

    def test_timeout_covers_calibration_and_full_measurement(self):
        for extra, minimum in (
            ([], 7200 + 10 * (60 + 900 + 20)),
            (["--fixed-qps=3200000", "--client-processes=32"], 7200),
        ):
            args, result = self.resolve(
                HardwareTopology(316, 158, 1040000, 2),
                [
                    "--warmup-seconds=60",
                    "--duration-seconds=7200",
                    "--timeout-seconds=10",
                    "--calibration-interval-seconds=900",
                    *extra,
                ],
            )
            self.assertGreater(args.timeout_seconds, minimum)
            self.assertEqual(
                args.timeout_seconds, result["client_plan"]["timeout_seconds"]
            )

    def test_factor_override_and_explicit_key_range(self):
        topology = HardwareTopology(252, 126, 320000)
        _, uncorrected = self.resolve(topology, ["--key-range-factor=1"])
        _, explicit = self.resolve(
            topology, ["--key-range-factor=0.8", "--key-count=123456"]
        )
        self.assertEqual(uncorrected["client_plan"]["params"]["key_count"], 194112768)
        self.assertEqual(explicit["client_plan"]["params"]["key_count"], 123456)

    def test_error_limit_is_published_to_clients(self):
        _, result = self.resolve(
            HardwareTopology(52, 26, 65536), ["--max-protocol-error-rate=0.01"]
        )
        self.assertEqual(result["server"]["max_protocol_error_rate"], 0.01)
        self.assertEqual(result["client_plan"]["max_protocol_error_rate"], 0.01)

    def test_invalid_error_limit_is_rejected(self):
        for rate in ("-0.1", "1.1", "nan", "inf", "invalid"):
            with self.subTest(rate=rate), patch("sys.stderr"):
                with self.assertRaises(SystemExit):
                    init_parser().parse_args(
                        ["server", f"--max-protocol-error-rate={rate}"]
                    )

    def test_memory_override_resizes_default_key_count(self):
        _, result = self.resolve(
            HardwareTopology(316, 158, 1040000, 2), ["--memory-mb=65536"]
        )
        self.assertEqual(result["client_plan"]["params"]["key_count"], 53_147_453)

    def test_selected_profile_sizes_keys_and_is_published_to_clients(self):
        profile = "./packages/ucache_bench/traffic_dist.json"
        _, result = self.resolve(
            HardwareTopology(316, 158, 1040000, 2),
            ["--memory-mb=65536", f"--distribution-config={profile}"],
        )
        params = result["client_plan"]["params"]
        self.assertEqual(params["distribution_config"], profile)
        self.assertEqual(params["key_count"], 53_147_453)

    def test_target_hit_ratio_override_and_explicit_range(self):
        topology = HardwareTopology(252, 126, 320000)
        _, sized = self.resolve(topology, ["--target-hit-ratio=1"])
        _, explicit = self.resolve(
            topology, ["--target-hit-ratio=0.5", "--key-count=123456"]
        )
        self.assertEqual(sized["client_plan"]["params"]["key_count"], 146_749_252)
        self.assertEqual(explicit["client_plan"]["params"]["key_count"], 123456)

    def test_invalid_target_hit_ratio_is_rejected_with_key_override(self):
        for ratio in ("0", "-1", "1.1", "nan", "inf"):
            with self.subTest(ratio=ratio):
                with self.assertRaisesRegex(ValueError, "target-hit-ratio"):
                    self.resolve(
                        HardwareTopology(252, 126, 320000),
                        [f"--target-hit-ratio={ratio}", "--key-count=123456"],
                    )

    def test_selected_profile_preserves_explicit_key_count(self):
        _, result = self.resolve(
            HardwareTopology(252, 126, 320000),
            [
                "--distribution-config=./packages/ucache_bench/traffic_dist.json",
                "--key-count=123456",
            ],
        )
        self.assertEqual(result["client_plan"]["params"]["key_count"], 123456)

    def test_missing_profile_is_rejected_before_server_launch(self):
        with self.assertRaises(FileNotFoundError):
            self.resolve(
                HardwareTopology(252, 126, 320000),
                ["--distribution-config=/nonexistent/ucache-profile.json"],
            )

    def test_explicit_resource_overrides_are_preserved(self):
        args, result = self.resolve(
            HardwareTopology(316, 158, 1040000, 2),
            [
                "--memory-mb=65536",
                "--hash-power=27",
                "--rpc-io-threads=64",
                "--key-count=100000",
                "--aggregate-qps=3200000",
                "--client-processes=32",
            ],
        )
        self.assertEqual(
            (args.memory_mb, args.hash_power, args.rpc_io_threads), (65536, 27, 64)
        )
        self.assertEqual(result["client_plan"]["params"]["key_count"], 100000)
        self.assertEqual(result["client_plan"]["params"]["open_loop_qps"], 100000)

    def test_extreme_selects_cpu_target(self):
        args, _ = self.resolve(HardwareTopology(64, 32, 64000), ["--variant=extreme"])
        self.assertEqual(args.target_cpu, 0.695)
        self.assertEqual(args.cpu_criterion, "process")

    def test_production_process_cpu_bands_and_sampling(self):
        args, result = self.resolve(HardwareTopology(52, 26, 65536))
        self.assertEqual(args.cpu_criterion, "process")
        self.assertEqual(args.target_cpu, 0.495)
        self.assertEqual(args.cpu_acceptance_min, 0.49)
        self.assertEqual(args.cpu_acceptance_max, 0.52)
        self.assertEqual(args.calibration_interval_seconds, 60)
        self.assertEqual(args.calibration_max_steps, 10)
        self.assertEqual(result["server"]["cpu_acceptance_max"], 0.52)

    def test_cpu_acceptance_overrides_are_independent_of_calibration(self):
        args, _ = self.resolve(
            HardwareTopology(52, 26, 65536),
            ["--cpu-acceptance-min=0.48", "--cpu-acceptance-max=0.53"],
        )
        self.assertEqual(args.target_cpu, 0.495)
        self.assertEqual(
            (args.cpu_acceptance_min, args.cpu_acceptance_max), (0.48, 0.53)
        )

    def test_invalid_cpu_acceptance_bounds_are_rejected(self):
        for overrides in (
            ["--cpu-acceptance-min=nan"],
            ["--cpu-acceptance-max=inf"],
            ["--cpu-acceptance-min=-0.1"],
            ["--cpu-acceptance-max=1.1"],
            ["--cpu-acceptance-min=0.53"],
            ["--cpu-acceptance-min=0.52", "--cpu-acceptance-max=0.49"],
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaisesRegex(ValueError, "CPU acceptance"):
                    self.resolve(HardwareTopology(52, 26, 65536), overrides)

    def test_fixed_rate_disables_calibration_and_preserves_load_plan(self):
        args, result = self.resolve(
            HardwareTopology(316, 158, 1040000, 2),
            ["--fixed-qps=3200000", "--client-processes=32"],
        )
        plan = result["client_plan"]
        self.assertEqual(args.auto_calibrate, 0)
        self.assertEqual(args.aggregate_qps, 3200000)
        self.assertEqual(args.target_cpu, 0.495)
        self.assertEqual(plan["load_mode"], "fixed")
        self.assertEqual(plan["aggregate_offered_qps"], 3200000)
        self.assertEqual(plan["params"]["open_loop_qps"], 100000)
        self.assertEqual(plan["params"]["duration_seconds"], 240)
        self.assertEqual(plan["max_protocol_error_rate"], 0.002)

    def test_invalid_fixed_rates_are_rejected(self):
        for overrides, message in (
            (["--fixed-qps=-1"], "non-negative"),
            (["--fixed-qps=3200000", "--aggregate-qps=3200000"], "not both"),
            (["--fixed-qps=3200001"], "divide evenly"),
            (["--fixed-qps=32"], "one arrival"),
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaisesRegex(ValueError, message):
                    self.resolve(
                        HardwareTopology(316, 158, 1040000, 2),
                        ["--client-processes=32", *overrides],
                    )

    def test_production_retains_reference_proxy_topology(self):
        for topology, processes, proxies, fanout in (
            (HardwareTopology(252, 126, 321232), 16, 80, 171),
            (HardwareTopology(316, 158, 1034673, 2), 20, 32, 343),
        ):
            with self.subTest(topology=topology):
                args, result = self.resolve(topology)
                plan = result["client_plan"]
                self.assertEqual(plan["hosts"], 1)
                self.assertEqual(plan["processes"], processes)
                self.assertEqual(plan["params"]["num_proxies"], proxies)
                self.assertEqual(plan["params"]["additional_fanout"], fanout)
                self.assertEqual(args.num_clients, processes)

    def test_extreme_derives_host_count_and_preserves_overrides(self):
        topology = HardwareTopology(252, 126, 321232)
        _, result = self.resolve(topology, ["--variant=extreme"])
        self.assertEqual(result["client_plan"]["hosts"], 3)
        self.assertEqual(result["client_plan"]["processes"], 8)
        _, result = self.resolve(
            topology,
            ["--num-client-hosts=2", "--client-processes=32", "--client-proxies=8"],
        )
        self.assertEqual(result["client_plan"]["hosts"], 2)
        self.assertEqual(result["client_plan"]["processes"], 16)
        self.assertEqual(result["client_plan"]["params"]["num_proxies"], 8)

    def test_cxl_capacity_and_interleave_are_autosized(self):
        topology = HardwareTopology(316, 158, 1034673, 2)
        args, _ = self.resolve(topology)
        self.assertEqual(args.memory_mb, 751424)
        self.assertEqual(args.hash_power, 31)
        self.assertEqual(args.server_numa_interleave, 1)
        args, _ = self.resolve(topology, ["--server-numa-interleave=0"])
        self.assertEqual(args.server_numa_interleave, 0)

    def test_v2_profile_remains_an_explicit_option(self):
        _, result = self.resolve(
            HardwareTopology(252, 126, 320000),
            ["--distribution-config=./packages/ucache_bench/traffic_dist_v2.json"],
        )
        self.assertEqual(result["client_plan"]["params"]["key_count"], 102425704)

    def test_connections_divide_across_clients_and_proxies(self):
        args, result = self.resolve(
            HardwareTopology(316, 158, 1040000, 2), ["--num-client-hosts=3"]
        )
        plan = result["client_plan"]
        params = plan["params"]
        self.assertEqual(args.num_clients, plan["processes"] * plan["hosts"])
        connections = (
            args.num_clients * params["num_proxies"] * (params["additional_fanout"] + 1)
        )
        self.assertGreaterEqual(connections, 220000)
        self.assertLessEqual(
            params["num_proxies"] * (params["additional_fanout"] + 1), 32768
        )

    def test_mismatched_registration_count_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "must equal"):
            self.resolve(HardwareTopology(64, 32, 64000), ["--num-clients=3"])


class InstructionPublicationTest(unittest.TestCase):
    def test_write_error_is_not_retried_as_connection_failure(self):
        args = argparse.Namespace(admin_port=1234)
        with (
            patch.object(runtime.socket, "create_connection") as connection,
            patch.object(
                runtime, "write_instructions", side_effect=PermissionError("read-only")
            ),
        ):
            with self.assertRaisesRegex(PermissionError, "read-only"):
                runtime.publish_when_ready(
                    args, pathlib.Path("unused"), threading.Event()
                )
        connection.assert_called_once()


class ClientCleanupTest(unittest.TestCase):
    def test_second_sigterm_does_not_interrupt_address_and_log_cleanup(self):
        plan = {
            "processes": 1,
            "timeout_seconds": 10,
            "interface": "eth0",
            "params": {},
        }
        old_handler = signal.getsignal(signal.SIGTERM)
        child = MagicMock()
        child.pid = 999999999
        waits = 0

        def wait(**kwargs):
            nonlocal waits
            waits += 1
            if waits == 1:
                raise KeyboardInterrupt()
            os.kill(os.getpid(), signal.SIGTERM)
            return 0

        child.wait.side_effect = wait
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / "client").mkdir()
            (root / "client/bind_source.so").touch()
            args = argparse.Namespace(
                server_host="server",
                server_port=1234,
                admin_port=1235,
                client_cpu_affinity=0,
            )
            with (
                patch.object(runtime, "fetch_plan", return_value=plan),
                patch.object(runtime, "source_addresses", return_value=["2001:db8::1"]),
                patch.object(runtime, "wait_for_source_addresses"),
                patch.object(runtime.os, "killpg"),
                patch.object(runtime.subprocess, "run") as command,
                patch.object(runtime.subprocess, "Popen", return_value=child),
                patch.object(runtime.time, "sleep"),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    runtime.launch_clients(args, root, root / "run.py")
            self.assertIn(
                call(
                    ["ip", "-6", "addr", "del", "2001:db8::1/128", "dev", "eth0"],
                    check=True,
                ),
                command.call_args_list,
            )
            self.assertTrue(child.wait.call_args_list)
        self.assertEqual(signal.getsignal(signal.SIGTERM), old_handler)


class ClientHealthTest(unittest.TestCase):
    def test_source_addresses_skip_empty_and_deprecated_entries(self):
        links = [
            {
                "addr_info": [
                    {},
                    {"local": "2803:6081::1", "deprecated": True},
                    {"local": "2401:db00:11c:4514:face:0:61:0"},
                ]
            }
        ]
        with patch(
            "cea.chips.benchpress.packages.ucache_bench.runtime.subprocess.check_output",
            return_value=json.dumps(links),
        ):
            addresses = source_addresses("eth0", 2)
        self.assertTrue(
            all(
                address.startswith("2401:db00:11c:4514:face:0:61:")
                for address in addresses
            )
        )
        self.assertEqual(len(set(addresses)), 2)

    def health(self, dropped, errors=0):
        return client_health(
            f"OPEN_LOOP_ACCOUNTING scheduled=100000 dropped_late={dropped} dropped_at_cap=0 dropped_at_window_end=0 completed_error={errors} timeouts=0 local_rejections=0 scheduled_conserved=true dispatched_conserved=true\n"
        )

    def test_scheduler_drops_flag_client_saturation(self):
        self.assertFalse(self.health(50)["saturated"])
        self.assertTrue(self.health(200)["saturated"])

    def test_protocol_errors_are_not_labeled_as_client_saturation(self):
        health = self.health(0, 25)
        self.assertEqual(health["errors"], 25)
        self.assertFalse(health["saturated"])

    def test_missing_accounting_cannot_qualify(self):
        with self.assertRaises(ValueError):
            client_health("client crashed")


class ClientAffinityLaunchTest(unittest.TestCase):
    def test_child_inherits_its_assigned_cpu_mask(self) -> None:
        cpus = sorted(os.sched_getaffinity(0))
        masks = [[cpus[0]], [cpus[-1]]]
        module = "cea.chips.benchpress.packages.ucache_bench.runtime"
        plan = {
            "processes": 2,
            "timeout_seconds": 60,
            "interface": "eth0",
            "params": {},
        }
        args = argparse.Namespace(
            server_host="server",
            server_port=11212,
            admin_port=11213,
            client_cpu_affinity=1,
        )
        code = (
            "import os,json;print('CPU_MASK '+json.dumps(sorted(os.sched_getaffinity(0))));"
            "print('OPEN_LOOP_ACCOUNTING scheduled=1000 dropped_late=0 dropped_at_cap=0 dropped_at_window_end=0 completed_error=0 timeouts=0 local_rejections=0 scheduled_conserved=true dispatched_conserved=true')"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "client").mkdir()
            (root / "client/bind_source.so").touch()
            with (
                patch(f"{module}.fetch_plan", return_value=plan),
                patch(f"{module}.source_addresses", return_value=["::1", "::2"]),
                patch(f"{module}.wait_for_source_addresses"),
                patch(f"{module}.subprocess.run"),
                patch(f"{module}.affinity.client_cpu_assignments", return_value=masks),
                patch(
                    f"{module}.client_command",
                    return_value=[sys.executable, "-c", code],
                ),
            ):
                runtime.launch_clients(args, root, root / "run.py")
            output = next(p for p in root.iterdir() if p.name.startswith("client_run_"))
            self.assertEqual(
                json.loads((output / "cpu-affinity.json").read_text())["processes"],
                masks,
            )
            for index, mask in enumerate(masks):
                log = (output / f"client-{index}.log").read_text()
                self.assertIn("CPU_MASK " + json.dumps(mask), log)


class SourceAddressReadinessTest(unittest.TestCase):
    def test_retries_unreachable_addresses_before_proceeding(self):
        module = "cea.chips.benchpress.packages.ucache_bench.runtime"
        destination = ("2401:db00::1", 11212, 0, 0)
        with (
            patch(
                f"{module}.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", destination)],
            ),
            patch(f"{module}.socket.socket") as socket_factory,
            patch(f"{module}.time.monotonic", return_value=0),
            patch(f"{module}.time.sleep") as sleep,
        ):
            connection = socket_factory.return_value.__enter__.return_value
            connection.connect.side_effect = [OSError("not routable"), None, None]
            wait_for_source_addresses(["2401:db00::2", "2401:db00::3"], "server", 11212)
        self.assertEqual(
            connection.bind.call_args_list,
            [
                call(("2401:db00::2", 0)),
                call(("2401:db00::3", 0)),
                call(("2401:db00::2", 0)),
            ],
        )
        self.assertEqual(connection.connect.call_args_list, [call(destination)] * 3)
        sleep.assert_called_once_with(1.0)
        socket_factory.assert_called_with(socket.AF_INET6, socket.SOCK_STREAM)

    def test_unreachable_addresses_fail_with_a_bounded_deadline(self):
        module = "cea.chips.benchpress.packages.ucache_bench.runtime"
        with (
            patch(
                f"{module}.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", ("::1", 11212))],
            ),
            patch(f"{module}.socket.socket") as socket_factory,
            patch(f"{module}.time.monotonic", side_effect=[0, 0, 0, 121]),
            patch(f"{module}.time.sleep"),
        ):
            connection = socket_factory.return_value.__enter__.return_value
            connection.connect.side_effect = OSError("not routable")
            with self.assertRaisesRegex(TimeoutError, "Source addresses cannot reach"):
                wait_for_source_addresses(["2401:db00::2"], "server", 11212)
        connection.connect.assert_called_once()
        connection.settimeout.assert_called_once_with(1.0)


class ReliabilityTest(unittest.TestCase):
    def test_custom_error_budget_boundary(self) -> None:
        for rate, scheduled, errors in [(0.01, 1000000, 10000), (0.29, 100, 29)]:
            with self.subTest(rate=rate):
                health = [{"scheduled": scheduled, "dropped": 0, "errors": errors}]
                result = runtime.reliability_summary(health, rate)
                self.assertTrue(result["reliability_passed"])
                self.assertEqual(result["max_protocol_error_rate"], rate)
                health[0]["errors"] += 1
                self.assertFalse(
                    runtime.reliability_summary(health, rate)["reliability_passed"]
                )

    def test_zero_error_budget(self) -> None:
        health = [{"scheduled": 1000000, "dropped": 0, "errors": 1}]
        self.assertFalse(runtime.reliability_summary(health, 0)["reliability_passed"])
        health[0]["errors"] = 0
        self.assertTrue(runtime.reliability_summary(health, 0)["reliability_passed"])

    def test_maximum_error_budget_preserves_accounting_gate(self) -> None:
        health = [{"scheduled": 1000, "dropped": 0, "errors": 1000}]
        self.assertTrue(runtime.reliability_summary(health, 1)["reliability_passed"])
        health[0]["dropped"] = 1001
        self.assertFalse(runtime.reliability_summary(health, 1)["reliability_passed"])

    def test_invalid_error_budget_is_rejected(self) -> None:
        for rate in (-0.1, 1.1, float("nan"), float("inf")):
            with self.subTest(rate=rate), self.assertRaises(argparse.ArgumentTypeError):
                runtime.reliability_summary([], rate)

    def test_error_budget_boundary(self) -> None:
        health = [{"scheduled": 1000000, "dropped": 0, "errors": 2000}]
        result = runtime.reliability_summary(health)
        self.assertTrue(result["reliability_passed"])
        self.assertEqual(result["protocol_error_rate"], 0.002)
        health[0]["errors"] = 2001
        self.assertFalse(runtime.reliability_summary(health)["reliability_passed"])

    def test_error_budget_is_aggregate(self) -> None:
        health = [
            {"scheduled": 1000, "dropped": 0, "errors": 36},
            {"scheduled": 240661263, "dropped": 0, "errors": 0},
        ]
        result = runtime.reliability_summary(health)
        self.assertEqual(result["protocol_errors"], 36)
        self.assertTrue(result["reliability_passed"])

    def test_pacing_drops_do_not_dilute_error_rate(self) -> None:
        health = [{"scheduled": 1000000, "dropped": 500000, "errors": 1001}]
        result = runtime.reliability_summary(health)
        self.assertEqual(result["attempted"], 500000)
        self.assertFalse(result["reliability_passed"])
        health[0]["errors"] = 1000
        self.assertTrue(runtime.reliability_summary(health)["reliability_passed"])

    def test_zero_and_invalid_traffic_fail(self) -> None:
        for scheduled, dropped, errors in [
            (0, 0, 0),
            (100, 100, 0),
            (100, 101, 0),
            (100, 0, -1),
        ]:
            with self.subTest(scheduled=scheduled, dropped=dropped, errors=errors):
                health = [
                    {"scheduled": scheduled, "dropped": dropped, "errors": errors}
                ]
                self.assertFalse(
                    runtime.reliability_summary(health)["reliability_passed"]
                )

    def test_pacing_saturation_does_not_gate_validation(self) -> None:
        output = (
            "OPEN_LOOP_ACCOUNTING scheduled=1000000 dropped_late=500000 "
            "dropped_at_cap=0 dropped_at_window_end=0 completed_error=1000 "
            "timeouts=0 local_rejections=0 scheduled_conserved=true "
            "dispatched_conserved=true\n"
        )
        health = [runtime.client_health(output)]
        result = {
            "codes": [0],
            "processes": health,
            **runtime.reliability_summary(health),
        }
        runtime.validate_client_health(result)
        self.assertTrue(health[0]["saturated"])
        self.assertEqual(health[0]["pacing_drop_rate"], 0.5)
        self.assertEqual(result["dropped"], 500000)

    def test_integrity_and_exit_failures_still_gate(self) -> None:
        health = [{"scheduled": 1000, "dropped": 0, "errors": 0, "conserved": False}]
        result = {
            "codes": [0],
            "processes": health,
            **runtime.reliability_summary(health),
        }
        with self.assertRaises(RuntimeError):
            runtime.validate_client_health(result)
        health[0]["conserved"] = True
        result["codes"] = [1]
        with self.assertRaises(RuntimeError):
            runtime.validate_client_health(result)

    def test_coordinator_can_apply_budget_across_instances(self) -> None:
        health = [{"scheduled": 1000, "dropped": 0, "errors": 36, "conserved": True}]
        result = {
            "codes": [0],
            "processes": health,
            **runtime.reliability_summary(health),
        }
        with self.assertRaises(RuntimeError):
            runtime.validate_client_health(result)
        runtime.validate_client_health(result, require_reliability=False)
        self.assertFalse(result["reliability_passed"])
        health[0]["conserved"] = False
        with self.assertRaises(RuntimeError):
            runtime.validate_client_health(result, require_reliability=False)


class ServerGroupTest(unittest.TestCase):
    def make_plan(self, fixed_qps=0):
        args = init_parser().parse_args(
            [
                "server",
                "--autosize=1",
                "--server-warmup=1",
                "--memory-mb=0",
                "--hash-power=0",
                "--num-client-hosts=2",
                f"--fixed-qps={fixed_qps}",
            ]
        )
        masks = [list(range(124)), list(range(124, 248))]
        with (
            patch.object(
                runtime.sizing,
                "detect_hardware",
                return_value=HardwareTopology(248, 248, 1_600_000, 2),
            ),
            patch.object(
                runtime.affinity, "client_cpu_assignments", return_value=masks
            ),
        ):
            return args, runtime.server_group_plan(args, 2)

    def test_instances_partition_total_memory_and_client_resources(self):
        args, plan = self.make_plan()
        instances = plan["instances"]
        self.assertEqual(
            args.memory_mb, sum(row["args"]["memory_mb"] for row in instances)
        )
        self.assertEqual(248, sum(len(row["cpus"]) for row in instances))
        client_plan = plan["client_plan"]
        self.assertEqual(client_plan["processes"], len(client_plan["process_params"]))
        self.assertEqual(
            {11212, 11214},
            {row["server_port"] for row in client_plan["process_params"]},
        )
        self.assertEqual(
            client_plan["processes"] * client_plan["hosts"],
            sum(row["args"]["num_clients"] for row in instances),
        )
        for row in instances:
            parsed = init_parser().parse_args(
                runtime.server_command(pathlib.Path("run.py"), row["args"])[3:]
            )
            self.assertEqual(row["port"], parsed.port)
            self.assertEqual(1, parsed.control_plane_external)
            self.assertEqual(
                plan["coordinator_port"], parsed.measurement_coordinator_port
            )

    def test_fixed_qps_is_preserved_across_instances(self):
        _, plan = self.make_plan(4_000_000)
        self.assertEqual(
            4_000_000, sum(row["args"]["fixed_qps"] for row in plan["instances"])
        )
        self.assertEqual(4_000_000, plan["client_plan"]["aggregate_offered_qps"])

    def test_instances_use_one_common_measurement_barrier(self):
        _, plan = self.make_plan()
        state = runtime.ServerGroupState(plan)
        with patch.object(runtime.time, "time_ns", return_value=1_000_000_000):
            pending = state.measurement_status(11212, 10, 950)
            second = state.measurement_status(11214, 60, 950)
            first = state.measurement_status(11212, 10, 950)
        self.assertTrue(pending.startswith("BARRIER_PROGRESS "))
        self.assertEqual("MEASUREMENT_START 61000000000", first)
        self.assertEqual(first, second)

    def test_peer_calibration_steps_advance_barrier_progress(self):
        _, plan = self.make_plan()
        state = runtime.ServerGroupState(plan)
        initial = state.measurement_status(11212, 10, 950)
        state.report_progress(11214, 6, "settling", 100, 1_000_000, -1)
        updated = state.measurement_status(11212, 10, 950)
        self.assertGreater(int(updated.split()[1]), int(initial.split()[1]))
        snapshot = json.loads(updated.split(" ", 3)[3])
        self.assertEqual(6, snapshot["instances"]["11214"]["step"])
        self.assertEqual([11212], snapshot["ready_ports"])

    def test_polling_and_fresh_progress_do_not_extend_total_wait(self):
        _, plan = self.make_plan()
        state = runtime.ServerGroupState(plan)
        with patch.object(runtime.time, "monotonic", return_value=0):
            state.measurement_status(11212, 10, 950)
        with patch.object(runtime.time, "monotonic", return_value=949):
            state.report_progress(11214, 9, "sampling", 100, 1_000_000, -1)
            self.assertTrue(
                state.measurement_status(11212, 10, 950).startswith("BARRIER_PROGRESS")
            )
        with patch.object(runtime.time, "monotonic", return_value=950):
            with self.assertRaisesRegex(RuntimeError, "total wait exceeded"):
                state.measurement_status(11212, 10, 950)

    def test_peer_failure_aborts_barrier_wait(self):
        _, plan = self.make_plan()
        state = runtime.ServerGroupState(plan)
        state.measurement_status(11212, 10, 950)
        state.report_progress(
            11214, 7, "failed", 100, 0, -1, "Missing client calibration health reports"
        )
        with self.assertRaisesRegex(RuntimeError, "Missing client calibration health"):
            state.measurement_status(11212, 10, 950)

    def test_barrier_rejects_larger_budgets_and_changed_guards(self):
        _, plan = self.make_plan()
        state = runtime.ServerGroupState(plan)
        with self.assertRaisesRegex(ValueError, "barrier timeout"):
            state.measurement_status(11212, 10, 951)
        state.measurement_status(11212, 10, 950)
        with self.assertRaisesRegex(ValueError, "guard changed"):
            state.measurement_status(11212, 60, 950)

    def test_calibration_events_are_persisted_and_duplicates_do_not_advance(self):
        _, plan = self.make_plan()
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "events.jsonl"
            state = runtime.ServerGroupState(plan, path)
            state.report_progress(11212, 1, "settling", 100, 10_000, -1)
            version = state.progress_version
            state.report_progress(11212, 1, "settling", 101, 10_000, -1)
            self.assertEqual(version, state.progress_version)
            state.report_progress(11212, 1, "sampling", 102, 10_000, -1)
            records = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(["100", "102"], [r["wall_time_ns"] for r in records])
        self.assertTrue(
            all(
                r["port"] == 11212 and int(r["coordinator_wall_time_ns"]) > 0
                for r in records
            )
        )

    def test_invalid_and_backwards_calibration_events_are_rejected(self):
        _, plan = self.make_plan()
        state = runtime.ServerGroupState(plan)
        state.report_progress(11212, 2, "sampling", 100, 10_000, -1)
        with self.assertRaisesRegex(ValueError, "backwards"):
            state.report_progress(11212, 2, "settling", 101, 10_000, -1)
        with self.assertRaisesRegex(ValueError, "Invalid"):
            state.report_progress(11216, 2, "sampling", 102, 10_000, -1)
        with self.assertRaisesRegex(ValueError, "Invalid"):
            state.report_progress(11214, 0, "sampling", 102, 10_000, -1)
        state.report_progress(11212, 2, "calibrated", 103, 10_000, -1)
        with self.assertRaisesRegex(ValueError, "backwards"):
            state.report_progress(11212, 3, "sampling", 104, 10_000, -1)

    def test_progress_and_ready_protocol_return_without_blocking_for_peer(self):
        _, plan = self.make_plan()
        state = runtime.ServerGroupState(plan)
        with runtime.ServerGroupService(0, state) as service:

            def request(message):
                connection, peer = socket.socketpair()
                thread = threading.Thread(
                    target=runtime.ServerGroupHandler,
                    args=(peer, ("local", 0), service),
                )
                with connection, peer:
                    connection.settimeout(2)
                    thread.start()
                    try:
                        connection.sendall((message + "\n").encode())
                        with connection.makefile("r") as reader:
                            response = reader.readline().strip()
                    finally:
                        thread.join(timeout=2)
                self.assertFalse(thread.is_alive())
                return response

            self.assertEqual("OK", request("PROGRESS 11214 6 sampling 100 10000 -1"))
            self.assertTrue(
                request("READY 11212 10 950").startswith("BARRIER_PROGRESS ")
            )
            released = request("READY 11214 10 950")
            self.assertTrue(released.startswith("MEASUREMENT_START "))
            self.assertEqual(released, request("READY 11212 10 950"))

    def test_failed_client_health_is_retained_for_diagnostics(self):
        _, plan = self.make_plan()
        state = runtime.ServerGroupState(plan)
        health = {
            "hostname": "client",
            "codes": [1] * plan["client_plan"]["processes"],
            "attempted": 100,
            "accounting_valid": True,
            "processes": [{"conserved": True}] * plan["client_plan"]["processes"],
        }
        state.report_health(health)
        self.assertIn("validation_error", state.health["client"])

    def test_health_snapshot_is_unchanged_by_late_reports(self):
        _, plan = self.make_plan()
        state = runtime.ServerGroupState(plan)
        count = plan["client_plan"]["processes"]
        health = {
            "hostname": "first",
            "codes": [1] * count,
            "attempted": 100,
            "accounting_valid": True,
            "processes": [{"conserved": True}] * count,
        }
        state.report_health(health)
        snapshot = state.wait_for_health(timeout=0)
        state.report_health(health | {"hostname": "second"})
        health["processes"][0]["conserved"] = False
        self.assertEqual(list(snapshot), ["first"])
        self.assertTrue(snapshot["first"]["processes"][0]["conserved"])
        self.assertEqual(len(state.health), 2)

    def test_memory_only_nodes_do_not_create_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            for index, cpus in enumerate(("0-127", "128-247", "")):
                path = root / f"node{index}"
                path.mkdir()
                (path / "cpulist").write_text(cpus)
            with (
                patch.object(runtime.affinity, "NODE_ROOT", root),
                patch.object(
                    runtime.os, "sched_getaffinity", return_value=set(range(248))
                ),
                patch.object(
                    runtime.sizing,
                    "detect_hardware",
                    return_value=HardwareTopology(248, 248, 1_600_000, 3),
                ),
            ):
                self.assertEqual(2, runtime.server_instance_count())
                self.assertEqual(4, runtime.server_instance_count(4))

    def test_physical_core_limit_scales_single_numa_node(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(runtime.affinity, "NODE_ROOT", pathlib.Path(directory)),
            patch.object(
                runtime.sizing,
                "detect_hardware",
                return_value=HardwareTopology(258, 129, 100_000),
            ),
        ):
            self.assertEqual(2, runtime.server_instance_count())

    def test_aggregate_retains_shutdown_warning_and_rejects_partial_window(self):
        _, plan = self.make_plan()
        health = {
            f"host-{index}": {
                "processes": [
                    {"scheduled": 1000, "dropped": 0, "errors": 1, "conserved": True}
                ],
                "codes": [0],
                "accounting_valid": True,
                "attempted": 1000,
            }
            for index in range(2)
        }
        text = (
            MeasurementShutdownTest.OUTPUT
            + """GET requests: 1000
GET hits: 840
GET misses: 160
SET requests: 100
DELETE requests: 0
Total ops: 1100
"""
        )
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            for instance in plan["instances"]:
                path = root / "instances" / str(instance["index"])
                path.mkdir(parents=True)
                result = runtime.server_measurement_result(text, -6, 240, 16)
                (path / "server-result.json").write_text(json.dumps(result))
                (path / "server_output.log").write_text(text)
            result = runtime.aggregate_server_results(plan, root, health)
            self.assertTrue(result["accepted"])
            self.assertTrue(result["shutdown"]["warning"])
            self.assertEqual(2000, result["qps"])
            self.assertEqual(84, result["hit_ratio_percent"])
            path = root / "instances/1/server-result.json"
            outcome = json.loads(path.read_text())
            outcome["measurement_window"]["wall_start_ns"] = "1000100000"
            outcome["measurement_window"]["wall_end_ns"] = "241000100000"
            path.write_text(json.dumps(outcome))
            self.assertTrue(
                runtime.aggregate_server_results(plan, root, health)["accepted"]
            )
            outcome["measurement_window"]["wall_start_ns"] = "1100000000"
            path.write_text(json.dumps(outcome))
            self.assertFalse(
                runtime.aggregate_server_results(plan, root, health)["accepted"]
            )
            outcome["measurement_complete"] = False
            path.write_text(json.dumps(outcome))
            result = runtime.aggregate_server_results(plan, root, health)
            self.assertFalse(result["accepted"])
            self.assertFalse(result["measurement_complete"])

    def test_fixed_qps_uses_final_instance_aligned_process_count(self):
        args = init_parser().parse_args(
            [
                "server",
                "--autosize=1",
                "--server-warmup=1",
                "--memory-mb=0",
                "--hash-power=0",
                "--num-client-hosts=2",
                "--fixed-qps=24024",
            ]
        )
        with (
            patch.object(
                runtime.sizing,
                "detect_hardware",
                return_value=HardwareTopology(258, 129, 100_000),
            ),
            patch.object(
                runtime.affinity,
                "client_cpu_assignments",
                return_value=[list(range(i * 86, (i + 1) * 86)) for i in range(3)],
            ),
        ):
            plan = runtime.server_group_plan(args, 3)
        self.assertEqual(24024, plan["client_plan"]["aggregate_offered_qps"])
        self.assertEqual(12, plan["client_plan"]["processes"])
