#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

import subprocess

from . import Monitor


class MPStat(Monitor):
    def __init__(self, interval, job_uuid, subdir=None):
        super(MPStat, self).__init__(interval, "mpstat", job_uuid, subdir=subdir)
        self.headers = []

    def run(self):
        args = ["mpstat", "-u", f"{self.interval}"]
        self.proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            encoding="utf-8",
            # CRITICAL: Run in its own process group so Monitor.terminate()
            # can killpg() the bash wrapper + mpstat cleanly without
            # signalling benchpress itself (which would raise
            # KeyboardInterrupt and abort cleanup of all subsequent
            # monitors).
            start_new_session=True,
        )
        super(MPStat, self).run()

    def process_output(self, line):
        """
        Process mpstat output line by line. Example output:
        ```
        Linux 5.12.0-xxxxxx (server.hostname)  10/24/2023    _x86_64_        (32 CPU)

        01:14:56 PM  CPU    %usr   %nice    %sys %iowait    %irq   %soft  %steal  %guest  %gnice   %idle
        01:14:57 PM  all    2.80    0.00    2.61    0.00    0.00    0.06    0.06    0.00    0.00   94.47
        01:14:58 PM  all    5.14    0.00    2.02    0.03    0.00    0.06    0.06    0.00    0.00   92.68
        01:14:59 PM  all    5.20    0.00    1.67    0.00    0.00    0.16    0.03    0.00    0.00   92.94
        01:15:00 PM  all    5.83    0.00    2.14    0.00    0.00    0.03    0.03    0.00    0.00   91.96
        01:15:01 PM  all    6.40    0.03    2.33    0.00    0.00    0.06    0.03    0.00    0.00   91.14
        01:15:02 PM  all    4.70    0.00    2.15    0.00    0.00    0.16    0.03    0.00    0.00   92.97
        01:15:03 PM  all    8.89    0.00    3.54    0.00    0.00    0.22    0.16    0.00    0.00   87.19
        ```
        """
        cells = line.split()
        if len(cells) < 2 or cells[0].count(":") != 2:
            return
        cpu_column = 2 if cells[1] in ("AM", "PM") else 1
        if len(cells) <= cpu_column:
            return
        if cells[cpu_column] == "CPU":
            if len(self.headers) == 0:
                self.headers = cells[cpu_column + 1 :]
        elif cells[cpu_column] == "all":
            values = cells[cpu_column + 1 :]
            if len(values) != len(self.headers):
                return
            obj = {"timestamp": " ".join(cells[:cpu_column])}
            for i in range(len(self.headers)):
                obj[self.headers[i]] = float(values[i])
            self.res.append(obj)
