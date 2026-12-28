"""The llama container's metrics collector (services/llama/collector.py) and
its entrypoint, run on the host against a scratch directory."""

from __future__ import annotations

import contextlib
import datetime
import gzip
import http.server
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests.support import SOURCE_ROOT

SPEC = importlib.util.spec_from_file_location("collector", SOURCE_ROOT / "services" / "llama" / "collector.py")
collector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collector)
ENTRYPOINT = SOURCE_ROOT / "services" / "llama" / "entrypoint.sh"

METRICS_BODY = """\
# HELP llamacpp:prompt_tokens_total Number of prompt tokens processed.
# TYPE llamacpp:prompt_tokens_total counter
llamacpp:prompt_tokens_total 1200
llamacpp:prompt_seconds_total 1.5
llamacpp:tokens_predicted_total 300
llamacpp:tokens_predicted_seconds_total 6.25
llamacpp:prompt_tokens_seconds 800.5
llamacpp:predicted_tokens_seconds 1e999
llamacpp:requests_processing 1
llamacpp:requests_deferred 0
llamacpp:n_busy_slots_per_decode 1
llamacpp:spec_decode_num_draft_tokens_total 90
llamacpp:spec_decode_num_accepted_tokens_total 81
llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="0"} 30
llamacpp:requests_processing{position="0"} 7
llamacpp:requests_deferred{slot="x"} 3
other:requests_processing 9
llamacpp:kv_cache_usage_ratio NaN
"""


class Stop(Exception):
    pass


class FilterTests(unittest.TestCase):
    def test_keep_takes_the_listed_unlabelled_finite_llamacpp_numbers_only(self) -> None:
        self.assertEqual(
            collector.keep(METRICS_BODY),
            {
                "llamacpp:prompt_tokens_total": 1200.0,
                "llamacpp:prompt_seconds_total": 1.5,
                "llamacpp:tokens_predicted_total": 300.0,
                "llamacpp:tokens_predicted_seconds_total": 6.25,
                "llamacpp:prompt_tokens_seconds": 800.5,
                "llamacpp:requests_processing": 1.0,
                "llamacpp:requests_deferred": 0.0,
                "llamacpp:spec_decode_num_draft_tokens_total": 90.0,
                "llamacpp:spec_decode_num_accepted_tokens_total": 81.0,
            },
        )
        self.assertEqual(collector.keep("llamacpp:requests_processing two\n"), {})

    def test_the_loaded_profile_is_a_valid_name_the_first_of_several(self) -> None:
        def models(*entries: tuple[object, str]) -> str:
            return json.dumps({"data": [{"id": name, "status": {"value": value}} for name, value in entries]})

        self.assertEqual(collector.loaded_profile(models(("b", "loaded"), ("a", "loaded"), ("c", "unloaded"))), "a")
        self.assertIsNone(collector.loaded_profile(models(("Bad,Name", "loaded"), ("x", "loading"))))
        self.assertIsNone(collector.loaded_profile(models((7, "loaded"))))
        for body in ("not json", "[]", '{"data": {}}', '{"data": [1, null]}'):
            self.assertIsNone(collector.loaded_profile(body), body)

    def test_a_line_has_every_column_and_leaves_what_is_missing_empty(self) -> None:
        metrics = collector.keep(METRICS_BODY)
        record = collector.line(1765100000.9, True, "ci-small", metrics, (1234.0, 32607.0, 87.25))
        self.assertTrue(record.endswith("\n"))
        fields = dict(zip(collector.COLUMNS, record.rstrip("\n").split(","), strict=True))
        self.assertEqual(fields["time"], "1765100000")
        self.assertEqual(fields["up"], "1")
        self.assertEqual(fields["profile"], "ci-small")
        self.assertEqual(fields["prompt_tokens_total"], "1200")
        self.assertEqual(fields["tokens_predicted_seconds_total"], "6.25")
        self.assertEqual(fields["predicted_tokens_seconds"], "")
        self.assertEqual(
            [fields[name] for name in collector.GPU_COLUMNS],
            ["1234", "32607", "87.25"],
        )
        empty = collector.line(5.0, False, None, {}, (None, None, None)).rstrip("\n").split(",")
        self.assertEqual(empty, ["5", "0", *[""] * (len(collector.COLUMNS) - 2)])
        # Neither utilization nor temperature is collected.
        self.assertFalse([name for name in collector.COLUMNS if "util" in name or "temp" in name])
        self.assertNotRegex(" ".join(collector.NVIDIA_SMI_QUERY), "utilization|temperature")

    def test_the_gpu_reading_is_the_first_lines_numbers(self) -> None:
        def reading(output: str, status: int = 0) -> tuple:
            script = f"import sys; print({output!r}); sys.exit({status})"
            return collector.gpu_reading([sys.executable, "-c", script])

        self.assertEqual(reading("1234, 32607, 87.25\n9, 9, 9"), (1234.0, 32607.0, 87.25))
        self.assertEqual(reading("1234, 32607, [N/A]"), (1234.0, 32607.0, None))
        self.assertEqual(reading("1234"), (1234.0, None, None))
        self.assertEqual(reading("1, 2, 3", status=1), (None, None, None))
        self.assertEqual(collector.gpu_reading(None), (None, None, None))
        self.assertEqual(collector.gpu_reading(["/nonexistent/nvidia-smi"]), (None, None, None))


class RouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.paths: list[str] = []
        answers = {"/models": '{"data":[{"id":"ci-small","status":{"value":"loaded"}}]}'}
        paths = self.paths

        class Router(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def do_GET(self) -> None:
                paths.append(self.path)
                body = answers.get(
                    self.path.partition("?")[0], METRICS_BODY if self.path.startswith("/metrics") else ""
                )
                self.send_response(200 if body else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

        server = http.server.HTTPServer(("127.0.0.1", 0), Router)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.original = collector.ROUTER
        collector.ROUTER = f"http://127.0.0.1:{server.server_port}"
        self.addCleanup(setattr, collector, "ROUTER", self.original)

    def test_scrape_reads_the_loaded_profile_without_loading_it(self) -> None:
        self.assertEqual(self.original, "http://127.0.0.1:8080")
        up, profile, metrics = collector.scrape()
        self.assertEqual((up, profile), (True, "ci-small"))
        self.assertEqual(metrics["llamacpp:requests_processing"], 1.0)
        self.assertEqual(self.paths, ["/models", "/metrics?model=ci-small&autoload=false"])

    def test_a_router_that_does_not_answer_is_down(self) -> None:
        collector.ROUTER = "http://127.0.0.1:9"
        self.assertEqual(collector.scrape(), (False, None, {}))


class DayFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="tokencrate-metrics-"))
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.today = datetime.date(2026, 12, 7)

    def write(self, name: str, text: str = "x\n") -> Path:
        path = self.directory / name
        path.write_text(text)
        return path

    def names(self) -> list[str]:
        return sorted(path.name for path in self.directory.iterdir())

    def test_append_writes_the_header_once_into_a_private_file(self) -> None:
        collector.append(str(self.directory), self.today, "1,1,a\n")
        collector.append(str(self.directory), self.today, "2,1,a\n")
        path = self.directory / "2026-12-07.csv"
        self.assertEqual(path.read_text().splitlines(), [",".join(collector.COLUMNS), "1,1,a", "2,1,a"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_a_collector_with_other_columns_writes_its_header_again(self) -> None:
        path = self.write("2026-12-07.csv", "time,up,profile\n1,1,a\n")
        collector.append(str(self.directory), self.today, "2,1,a\n", check=True)
        collector.append(str(self.directory), self.today, "3,1,a\n", check=True)
        collector.append(str(self.directory), self.today, "4,1,a\n")
        header = ",".join(collector.COLUMNS)
        self.assertEqual(path.read_text().splitlines(), ["time,up,profile", "1,1,a", header, "2,1,a", "3,1,a", "4,1,a"])
        # A finished day joins a gzip file of the old columns with its header.
        packed = self.directory / "2026-12-06.csv.gz"
        packed.write_bytes(gzip.compress(b"time,up,profile\n1,1,a\n"))
        self.write("2026-12-06.csv", header + "\n5,1,a\n")
        collector.maintain(str(self.directory), self.today)
        self.assertEqual(
            gzip.decompress(packed.read_bytes()).decode().splitlines(), ["time,up,profile", "1,1,a", header, "5,1,a"]
        )

    def test_a_new_header_after_a_torn_line_starts_its_own_line(self) -> None:
        # A full disk left half a line of a collector with other columns.
        path = self.write("2026-12-07.csv", "time,up,profile\n1,1,a\n17")
        collector.append(str(self.directory), self.today, "2,1,a\n", check=True)
        header = ",".join(collector.COLUMNS)
        self.assertEqual(path.read_text().splitlines(), ["time,up,profile", "1,1,a", "17", header, "2,1,a"])

    def test_append_never_follows_a_link(self) -> None:
        target = self.write("elsewhere")
        (self.directory / "2026-12-07.csv").symlink_to(target)
        with self.assertRaises(OSError):
            collector.append(str(self.directory), self.today, "1,1,a\n")
        self.assertEqual(target.read_text(), "x\n")

    def test_maintain_gzips_finished_days_and_deletes_old_ones(self) -> None:
        kept = self.write("2026-12-06.csv", "header\n1,1,a\n")
        self.write("2026-12-07.csv")
        self.write("2026-09-08.csv")  # 90 days before today: kept
        (self.directory / "2026-09-08.csv.gz").write_bytes(gzip.compress(b"x\n"))
        self.write("2026-09-07.csv")  # 91 days: deleted
        self.write("2026-09-07.csv.gz")
        self.write("2026-12-05.csv.gz.tmp")  # an interrupted compression
        self.write("2026-12-05.csv.gz")
        self.write("notes.txt")
        self.write("2026-13-01.csv")
        (self.directory / "2026-01-01.csv").symlink_to(self.directory / "notes.txt")
        collector.maintain(str(self.directory), self.today)
        self.assertEqual(
            self.names(),
            [
                "2026-01-01.csv",
                "2026-09-08.csv.gz",
                "2026-12-05.csv.gz",
                "2026-12-06.csv.gz",
                "2026-12-07.csv",
                "2026-13-01.csv",
                "notes.txt",
            ],
        )
        self.assertFalse(kept.exists())
        packed = self.directory / "2026-12-06.csv.gz"
        self.assertEqual(gzip.decompress(packed.read_bytes()), b"header\n1,1,a\n")
        self.assertEqual(stat.S_IMODE(packed.stat().st_mode), 0o600)
        self.assertEqual(collector.RETENTION_DAYS, 90)

    def test_a_clock_far_ahead_deletes_nothing_collected(self) -> None:
        # The old retention counted from the clock alone: one sample in 2036
        # deleted every day file, today's included.
        for back in range(collector.RETENTION_DAYS + 1):
            day = self.today - datetime.timedelta(days=back)
            self.write(f"{day.isoformat()}.csv" if back == 0 else f"{day.isoformat()}.csv.gz")
        self.write("2036-01-02.csv.gz")  # left by an earlier clock step
        before = self.names()
        collector.maintain(str(self.directory), datetime.date(2037, 1, 1))
        self.assertEqual(self.names(), [*before[:-2], "2026-12-07.csv.gz", "2036-01-02.csv.gz"])
        # Back on the right clock, a future day file is kept, never deleted.
        collector.maintain(str(self.directory), self.today)
        self.assertIn("2036-01-02.csv.gz", self.names())
        self.assertEqual(len(self.names()), collector.RETENTION_DAYS + 2)
        # After a stop of days, retention counts from the newest day that
        # follows another until the collector has written yesterday's.
        stopped = self.today + datetime.timedelta(days=10)
        collector.maintain(str(self.directory), stopped)
        self.assertEqual(len(self.names()), collector.RETENTION_DAYS + 2)
        self.write(f"{(stopped - datetime.timedelta(days=1)).isoformat()}.csv.gz")
        collector.maintain(str(self.directory), stopped)
        self.assertEqual(self.names()[0], "2026-09-18.csv.gz")

    def test_days_used_apart_expire_from_the_last_one_before_today(self) -> None:
        # No two adjacent days: retention counts from 2026-11-30, the newest
        # earlier day file within RETENTION_DAYS of today.
        for name in ("2026-01-05.csv.gz", "2026-06-01.csv.gz", "2026-11-30.csv.gz", "2036-01-02.csv.gz"):
            self.write(name)
        collector.maintain(str(self.directory), self.today)
        self.assertEqual(self.names(), ["2026-11-30.csv.gz", "2036-01-02.csv.gz"])
        # A newest day file further back than that anchors nothing.
        self.write("2026-06-01.csv.gz")
        collector.maintain(str(self.directory), datetime.date(2027, 3, 1))
        self.assertEqual(self.names(), ["2026-06-01.csv.gz", "2026-11-30.csv.gz", "2036-01-02.csv.gz"])

    def test_samples_for_a_day_already_gzipped_are_added_to_it(self) -> None:
        header = ",".join(collector.COLUMNS) + "\n"
        packed = self.directory / "2026-12-06.csv.gz"
        earlier = header + "".join(f"{n},1,a\n" for n in range(100))
        packed.write_bytes(gzip.compress(earlier.encode()))
        self.write("2026-12-06.csv", header + "500,1,a\n")
        collector.maintain(str(self.directory), self.today)
        self.assertEqual(self.names(), ["2026-12-06.csv.gz"])
        self.assertEqual(gzip.decompress(packed.read_bytes()).decode(), earlier + "500,1,a\n")
        # A stop between the gzip file's replacement and the CSV file's
        # unlink leaves both; the next maintenance adds nothing twice.
        self.write("2026-12-06.csv", header + "500,1,a\n")
        collector.maintain(str(self.directory), self.today)
        self.assertEqual(gzip.decompress(packed.read_bytes()).decode(), earlier + "500,1,a\n")
        # A gzip file that cannot be read keeps the CSV file beside it.
        packed.write_bytes(b"not gzip")
        self.write("2026-12-06.csv", header + "600,1,a\n")
        with self.assertRaises(OSError):
            collector.maintain(str(self.directory), self.today)
        self.assertEqual(self.names(), ["2026-12-06.csv", "2026-12-06.csv.gz"])

    def test_a_planted_temporary_name_stops_only_its_own_day(self) -> None:
        outside = self.write("outside", "secret\n")
        self.write("2026-12-04.csv", "four\n")
        (self.directory / "2026-12-04.csv.gz.tmp").mkdir()
        self.write("2026-12-05.csv", "five\n")
        (self.directory / "2026-12-05.csv.gz.tmp").symlink_to(outside)
        self.write("2026-12-06.csv", "six\n")
        self.write("2026-09-01.csv.gz")
        with self.assertRaises(OSError):
            collector.maintain(str(self.directory), self.today)
        self.assertEqual(
            self.names(),
            [
                "2026-12-04.csv",
                "2026-12-04.csv.gz.tmp",
                "2026-12-05.csv",
                "2026-12-05.csv.gz.tmp",
                "2026-12-06.csv.gz",
                "outside",
            ],
        )
        self.assertEqual(outside.read_text(), "secret\n")
        self.assertEqual(gzip.decompress((self.directory / "2026-12-06.csv.gz").read_bytes()), b"six\n")

    def test_a_clock_step_ahead_and_back_loses_no_sample(self) -> None:
        noon = datetime.datetime(2026, 12, 7, 12, tzinfo=datetime.UTC).timestamp()
        ahead = datetime.datetime(2036, 1, 1, tzinfo=datetime.UTC).timestamp()
        midnight = datetime.datetime(2026, 12, 8, tzinfo=datetime.UTC).timestamp()
        # Each sample reads the clock twice: for its time, then for the sleep.
        times = iter(value for at in (noon, ahead, noon + 10, midnight + 5) for value in (at, at))
        slept: list[float] = []
        reports = io.StringIO()

        def sleep(seconds: float) -> None:
            slept.append(seconds)
            if len(slept) == 4:
                raise Stop

        original = collector.scrape
        collector.scrape = lambda: (True, "ci-small", {})
        self.addCleanup(setattr, collector, "scrape", original)
        old = self.write("2026-09-09.csv.gz")  # 90 days before the last sample
        with self.assertRaises(Stop), contextlib.redirect_stderr(reports):
            collector.run(str(self.directory), clock=lambda: next(times), sleep=sleep)
        self.assertEqual(reports.getvalue(), "")
        self.assertTrue(old.exists())
        self.assertEqual(self.names(), ["2026-09-09.csv.gz", "2026-12-07.csv.gz", "2026-12-08.csv", "2036-01-01.csv"])
        day = gzip.decompress((self.directory / "2026-12-07.csv.gz").read_bytes()).decode().splitlines()
        self.assertEqual(day[0], ",".join(collector.COLUMNS))
        self.assertEqual([row.split(",")[0] for row in day[1:]], [str(int(noon)), str(int(noon + 10))])

    def test_run_samples_on_the_interval_and_rotates_when_the_day_changes(self) -> None:
        midnight = datetime.datetime(2026, 12, 7, tzinfo=datetime.UTC).timestamp()
        times = iter([midnight - 5, midnight - 5, midnight, midnight + 1])
        slept: list[float] = []

        def sleep(seconds: float) -> None:
            slept.append(seconds)
            if len(slept) == 2:
                raise Stop

        original = collector.scrape
        collector.scrape = lambda: (True, "ci-small", {"llamacpp:requests_processing": 2.0})
        self.addCleanup(setattr, collector, "scrape", original)
        with self.assertRaises(Stop):
            collector.run(str(self.directory), clock=lambda: next(times), sleep=sleep)
        self.assertEqual(slept, [5.0, 4.0])
        self.assertEqual(self.names(), ["2026-12-06.csv.gz", "2026-12-07.csv"])
        yesterday = gzip.decompress((self.directory / "2026-12-06.csv.gz").read_bytes()).decode().splitlines()
        self.assertEqual(len(yesterday), 2)
        self.assertTrue(yesterday[1].startswith(f"{int(midnight - 5)},1,ci-small,"))
        today = (self.directory / "2026-12-07.csv").read_text().splitlines()
        self.assertEqual(today[0], ",".join(collector.COLUMNS))
        self.assertEqual(len(today[1].split(",")), len(collector.COLUMNS))

    def test_main_refuses_a_directory_it_cannot_write(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root writes everywhere")
        self.directory.chmod(0o500)
        self.addCleanup(self.directory.chmod, 0o700)
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(collector.main([str(self.directory)]), 1)
            self.assertEqual(collector.main([]), 2)
        self.assertIn("collecting nothing", said.getvalue())


class EntrypointTests(unittest.TestCase):
    def run_entrypoint(self, value: str | None) -> tuple[str, str]:
        scratch = Path(tempfile.mkdtemp(prefix="tokencrate-llama-entrypoint-"))
        self.addCleanup(shutil.rmtree, scratch, True)
        record = scratch / "python3.args"
        fake = scratch / "python3"
        fake.write_text(f'#!/bin/sh\nprintf "%s " "$@" > {record}\n')
        fake.chmod(0o755)
        # Besides the fake python3, the entrypoint looks up rm.
        os.symlink(shutil.which("rm"), scratch / "rm")
        # What a server that was killed left at its socket's path.
        left = scratch / "llama.sock"
        left.touch()
        environment = {"PATH": str(scratch), "TOKENCRATE_SOCKET": str(left)}
        if value is not None:
            environment["LLM_DASHBOARD"] = value
        done = subprocess.run(
            ["/bin/sh", str(ENTRYPOINT), "/bin/sh", "-c", 'echo "server $0"', "args"],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertFalse(left.exists(), "llama-server does not start over a socket file")
        for _ in range(50):
            if record.exists() or value in (None, "false", "0", "off"):
                break
            time.sleep(0.05)
        return done.stdout, record.read_text() if record.exists() else ""

    def test_the_collector_starts_only_when_the_switch_is_on_and_the_server_replaces_the_script(self) -> None:
        for value in ("true", "TRUE", "1", "yes", "On"):
            with self.subTest(value=value):
                output, started = self.run_entrypoint(value)
                self.assertEqual(output, "server args\n")
                self.assertEqual(started, "-I /opt/tokencrate/collector.py /var/lib/tokencrate/metrics ")
        for value in (None, "false", "0", "off"):
            with self.subTest(value=value):
                output, started = self.run_entrypoint(value)
                self.assertEqual(output, "server args\n")
                self.assertEqual(started, "")


if __name__ == "__main__":
    unittest.main()
