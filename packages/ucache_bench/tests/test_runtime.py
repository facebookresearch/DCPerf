# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

from __future__ import annotations

import argparse
import json
import pathlib
import tempfile
import unittest

from cea.chips.benchpress.packages.ucache_bench import runtime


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
