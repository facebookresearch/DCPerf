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
import socket
import socketserver
import sys
import tempfile
import unittest
from unittest.mock import call, patch

from cea.chips.benchpress.packages.ucache_bench import runtime
from cea.chips.benchpress.packages.ucache_bench.runtime import (
    client_health,
    source_addresses,
    wait_for_source_addresses,
)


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
