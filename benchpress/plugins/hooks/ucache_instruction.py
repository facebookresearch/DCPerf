# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

import logging
import os
import pathlib
import shutil
import threading

from benchpress.lib import util
from benchpress.lib.hook import Hook

logger: logging.Logger = logging.getLogger(__name__)


class UcacheInstructionHook(Hook):
    def before_job(self, opts, job):
        self.stop = threading.Event()
        self.thread = None
        if job.args and job.args[0] != "server":
            return
        root = pathlib.Path(os.environ.get("BENCHPRESS_ROOT", os.getcwd()))
        self.path = root / "benchmarks/ucache_bench/client_instructions.txt"
        self.artifact_root = self.path.parent
        for name in (
            "breakdown.csv",
            "server-result.json",
            "latest_server_run.txt",
            "runtime_configuration.json",
            "server_output.log",
            "control_plane.log",
        ):
            (self.artifact_root / name).unlink(missing_ok=True)
        self.path.unlink(missing_ok=True)
        self.thread = threading.Thread(target=self.print_instructions)
        self.thread.start()

    def print_instructions(self):
        while not self.stop.wait(1):
            try:
                instructions = self.path.read_text()
            except FileNotFoundError:
                continue
            logger.warning(instructions)
            return

    def after_job(self, opts, job):
        self.stop.set()
        if self.thread is not None:
            self.thread.join()
            if not job.args or job.args[0] != "server":
                return
            directory = pathlib.Path(util.create_benchmark_metrics_dir(job.uuid))
            pointer = self.artifact_root / "latest_server_run.txt"
            if pointer.is_file():
                source = pathlib.Path(pointer.read_text().strip()).resolve()
                if source.parent != self.artifact_root.resolve():
                    raise ValueError(
                        "Server artifact directory is outside benchmark installation"
                    )
                shutil.copytree(source, directory / "servers", dirs_exist_ok=True)
            for name in (
                "breakdown.csv",
                "server-result.json",
                "runtime_configuration.json",
                "server_output.log",
                "control_plane.log",
                "client_instructions.txt",
            ):
                source = self.artifact_root / name
                if source.is_file():
                    shutil.copyfile(source, directory / name)
