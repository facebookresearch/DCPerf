#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

import unittest

from benchpress.plugins.parsers.adsim import AdSimParser

HEADER = (
    "seq,requested_qps,achieved_qps,target_latency_quantile,"
    "target_latency_usec,achieved_latency_usec"
)
ROWS = [
    "1,15.500,15.8608,P95,989000,734752.34",
    "7,23.203,22.8548,P95,989000,977495",
]
EXPECTED = {
    "final_requested_qps": 23.203,
    "final_achieved_qps": 22.8548,
    "target_latency_percentile": "P95",
    "target_latency_msec": 989.0,
    "final_latency_msec": 977.495,
    "success": True,
}
LOGGER = "benchpress.plugins.parsers.adsim"


class AdSimParserTest(unittest.TestCase):
    def parse(self, stdout):
        return AdSimParser().parse(stdout, [], 0)

    def test_last_row(self):
        self.assertEqual(self.parse([HEADER, *ROWS]), EXPECTED)

    def test_trailing_blank_lines(self):
        stdout = [HEADER, *ROWS, "", "  ", "\t"]
        self.assertEqual(self.parse(stdout), EXPECTED)
        # The caller's lines are left as they were
        self.assertEqual(stdout, [HEADER, *ROWS, "", "  ", "\t"])

    def test_no_output(self):
        for stdout in ([], [""], ["   ", "\t", ""]):
            with self.subTest(stdout=stdout):
                with self.assertLogs(LOGGER, "WARNING"):
                    self.assertEqual(self.parse(stdout), {"success": False})

    def test_malformed_last_row(self):
        stdout = [HEADER, "7,not-a-number,22.8,P95,989000,977495", ""]
        with self.assertLogs(LOGGER, "WARNING"):
            self.assertEqual(self.parse(stdout), {"success": False})


if __name__ == "__main__":
    unittest.main()
