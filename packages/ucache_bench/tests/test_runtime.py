# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

from __future__ import annotations

import argparse
import json
import os
import pathlib
import socket
import sys
import tempfile
import unittest
from unittest.mock import call, patch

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
        self.assertEqual(args.target_cpu, 0.8)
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
