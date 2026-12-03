#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.


class TaoBenchServerSnapshot:
    KEYS = ["fast_qps", "hit_rate", "slow_qps", "slow_qps_oom", "nanosleeps_per_sec"]

    def __init__(self, line):
        if line.strip().startswith("OUT OF MEMORY"):
            self.is_oom = True
            self.valid = True
        if not line.strip().startswith("fast_qps ="):
            if not hasattr(self, "valid"):
                self.valid = False
            return
        self.is_oom = False
        items = line.split(",")
        for keyvalue in items:
            try:
                key, value = keyvalue.split("=", maxsplit=2)
                key = key.strip()
                value = value.strip()
                if key in self.KEYS:
                    setattr(self, key, float(value))
            except ValueError:
                continue
        # all keys must be present in order to be a valid datapoint
        self.valid = True
        for key in self.KEYS:
            if not hasattr(self, key):
                self.valid = False
                break

    def get(self, key):
        if key in self.KEYS and not hasattr(self, key):
            return 0.0
        return getattr(self, key)


def _parse_client_stats_table(lines, metrics):
    """Extract set_qps/qps from memtier stats table lines."""
    for line in lines:
        items = line.split()
        if line.strip().startswith("Sets"):
            metrics["set_qps"] = float(items[1])
        elif line.strip().startswith("Gets"):
            metrics["qps"] = float(items[1])


class TaoBenchParser:
    # Minimum hit rate for a server data point to be considered in
    # result qps calculation
    MIN_HIT_RATE = 0.88
    MAX_DATA_POINTS = int(360 / 5 - 10)

    def __init__(
        self,
        server_csv_name="server.csv",
        skip_hit_rate_check=False,
        drop_first_samples=0,
        drop_last_samples=0,
    ):
        self.server_csv_name = server_csv_name
        self.skip_hit_rate_check = skip_hit_rate_check
        self.drop_first_samples = drop_first_samples
        self.drop_last_samples = drop_last_samples

    def parse(self, stdout, stderr, returncode):
        """Extracts TAO bench results from stdout."""
        metrics = {"role": "unknown"}
        server_snapshots = []
        warmup_done = False
        exec_done = False
        # Lines after the most recent ALL STATS marker, kept so a client
        # log with a single execution (one ALL STATS table) still yields
        # qps/set_qps below.
        pending_table_lines = []
        for line in stdout:
            items = line.split()
            # server metrics
            if line.strip().startswith("fast_qps =") or line.strip().startswith(
                "OUT OF MEMORY"
            ):
                metrics["role"] = "server"
                server_snapshots.append(TaoBenchServerSnapshot(line))
            # client metrics
            if line.strip().startswith("ALL STATS"):
                exec_done = warmup_done
                warmup_done = True
                metrics["role"] = "client"
                pending_table_lines = []
            elif exec_done:
                if line.strip().startswith("Sets"):
                    metrics["set_qps"] = float(items[1])
                elif line.strip().startswith("Gets"):
                    metrics["qps"] = float(items[1])
            elif warmup_done:
                pending_table_lines.append(line)
        if (
            metrics["role"] == "client"
            and not exec_done
            and not server_snapshots
            and "qps" not in metrics
        ):
            _parse_client_stats_table(pending_table_lines, metrics)
        # calcualte server-side QPS
        if metrics["role"] == "server":
            self.process_server_snapshots(metrics, server_snapshots)
            self.generate_server_csv(server_snapshots)
        return metrics

    def generate_server_csv(self, server_snapshots):
        lines = []
        lines.append(
            "seq,total_qps,fast_qps,hit_rate,slow_qps,is_oom,slow_qps_oom,nanosleeps_per_sec\n"
        )

        seq = 0
        for snapshot in server_snapshots:
            fast_qps = snapshot.get("fast_qps")
            slow_qps = snapshot.get("slow_qps")
            is_oom = 1 if snapshot.is_oom else 0
            total_qps = fast_qps + slow_qps
            nanosleeps_per_sec = snapshot.get("nanosleeps_per_sec")
            lines.append(
                f"{seq},{total_qps},{fast_qps},"
                + f"{snapshot.get('hit_rate')},{slow_qps},{is_oom},"
                + f"{snapshot.get('slow_qps_oom')},{nanosleeps_per_sec}\n"
            )
            seq += 1

        with open(f"benchmarks/tao_bench/{self.server_csv_name}", "w") as table:
            table.writelines(lines)

    def validate_server_metrics(self, metrics, returncode, test_time) -> list[str]:
        """Raise ValueError on invalid metrics; return non-fatal warnings,
        such as a nonzero exit status."""
        errors = []
        warnings = []
        minimum_data_points = max(
            min(test_time, 360) // 5
            - 14
            - self.drop_first_samples
            - self.drop_last_samples,
            1,
        )
        if returncode != 0:
            warnings.append(
                f"server did not exit gracefully (exit status {returncode})"
            )
        if metrics.get("role") != "server":
            errors.append(f"unexpected role {metrics.get('role', 'missing')}")
        if metrics.get("num_data_points", 0) < minimum_data_points:
            errors.append(
                f"expected at least {minimum_data_points} data points, got "
                f"{metrics.get('num_data_points', 0)}"
            )
        if metrics.get("total_qps", 0) <= 0:
            errors.append("total QPS is zero")
        if (
            not self.skip_hit_rate_check
            and metrics.get("hit_ratio", 0) < self.MIN_HIT_RATE
        ):
            errors.append(
                f"hit ratio {metrics.get('hit_ratio', 0):.4f} is below "
                f"{self.MIN_HIT_RATE:.2f}"
            )
        if errors:
            raise ValueError("; ".join(errors))
        return warnings

    def process_server_snapshots(self, metrics, server_snapshots):
        selected = []
        for snapshot in reversed(server_snapshots):
            if not snapshot.valid:
                continue
            # Also filter out data points with low hit rate
            if snapshot.get("fast_qps") > 1 and (
                self.skip_hit_rate_check
                or snapshot.get("hit_rate") >= self.MIN_HIT_RATE
            ):
                selected.append(snapshot)
            if len(selected) >= self.MAX_DATA_POINTS:
                break
        # `selected` is newest first, so the last samples are at its start.
        selected = selected[
            self.drop_last_samples : max(len(selected) - self.drop_first_samples, 0)
        ]
        counter = len(selected)
        total_fast_qps = 0
        total_slow_pqs = 0
        for snapshot in selected:
            total_fast_qps += snapshot.get("fast_qps")
            total_slow_pqs += snapshot.get("slow_qps")
        if counter > 0:
            metrics["fast_qps"] = total_fast_qps / counter
            metrics["slow_qps"] = total_slow_pqs / counter
        else:
            metrics["fast_qps"] = 0
            metrics["slow_qps"] = 0
        metrics["total_qps"] = metrics["fast_qps"] + metrics["slow_qps"]
        if metrics["total_qps"] > 0:
            metrics["hit_ratio"] = metrics["fast_qps"] / metrics["total_qps"]
        else:
            metrics["hit_ratio"] = 0
        metrics["num_data_points"] = counter
