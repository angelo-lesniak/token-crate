"""The stats server's history (`GET /history`) over generated day files of
the metrics collector: the bucket ladder, the aggregation, the caches, the
strict reading, and the time it takes."""

from __future__ import annotations

import calendar
import datetime
import gzip
import importlib.util
import itertools
import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.support import SOURCE_ROOT
from tokencrate.stats import history

SPEC = importlib.util.spec_from_file_location("collector", SOURCE_ROOT / "services" / "llama" / "collector.py")
collector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collector)

HEADER = ",".join(history.COLUMNS) + "\n"
TODAY = datetime.date(2026, 12, 7)
MIDNIGHT = calendar.timegm(TODAY.timetuple())
NOW = MIDNIGHT + 12 * 3600


def line(t: int, profile: str = "ci-small", counters=(0, 0, 0, 0), speeds=("", ""), gauges=("", ""), gpu=("", "", "")):
    """One sample in the collector's column order."""
    fields = [t, 1, profile, *speeds, *counters, *gauges, *gpu]
    return ",".join(str(field) for field in fields) + "\n"


def busy_day(start: int, every: int = 5) -> str:
    """A day of samples every `every` seconds of one profile at work."""
    lines = [HEADER]
    for index in range(0, history.DAY // every):
        t = start + index * every
        counters = (index * 120, round(index * 0.15, 2), index * 40, round(index * 1.0, 2))
        lines.append(
            line(t, "qwen3-coder-64k", counters, (812.5, 41.25), (index % 3, index % 2), (21244, 32607, 312.5))
        )
    return "".join(lines)


def write(directory: Path, day: datetime.date, text: str, packed: bool) -> Path:
    path = directory / f"{day.isoformat()}.csv{'.gz' if packed else ''}"
    path.write_bytes(gzip.compress(text.encode(), compresslevel=1) if packed else text.encode())
    return path


class HistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory(prefix="tokencrate-history-")
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "metrics"
        self.directory.mkdir()
        self.history = history.History(self.directory)

    def test_the_reader_knows_every_column_it_reads_by_the_collectors_name(self) -> None:
        self.assertLessEqual(set(history.COLUMNS), set(collector.COLUMNS))
        self.assertEqual(history.SAMPLE_INTERVAL, collector.SAMPLE_INTERVAL)

    def test_each_preset_gets_its_rung_of_the_ladder(self) -> None:
        expected = {"15m": (5, 180), "1h": (5, 720), "6h": (30, 720), "24h": (60, 1440)}
        expected |= {"7d": (600, 1008), "30d": (1800, 1440), "90d": (7200, 1080)}
        for name, (bucket, points) in expected.items():
            answer = self.history.answer(f"range={name}", NOW)
            self.assertEqual(answer["bucket_s"], bucket, name)
            self.assertIn(len(answer["t"]), (points, points + 1), name)
            self.assertTrue(all(len(values) == len(answer["t"]) for values in answer["series"].values()), name)
        self.assertEqual(self.history.answer("", NOW)["bucket_s"], 30)
        zoom = self.history.answer(f"from={NOW - 7200}&to={NOW}", NOW)
        self.assertEqual((zoom["bucket_s"], zoom["from"], zoom["to"]), (5, NOW - 7200, NOW))

    def test_without_day_files_every_bucket_is_a_gap(self) -> None:
        answer = self.history.answer("range=1h", NOW)
        self.assertEqual(
            (answer["coverage"], answer["newest_t"], answer["gpu"], answer["profiles"]), (0, None, False, [])
        )
        self.assertEqual(set(answer["series"]["generation"]), {None})
        self.assertEqual(history.History(self.directory / "missing").answer("range=1h", NOW)["coverage"], 0)

    def test_buckets_aggregate_per_the_specification(self) -> None:
        t0 = MIDNIGHT + 3600
        write(
            self.directory,
            TODAY,
            HEADER
            + line(t0, "a", (0, 0, 0, 0), (0, 0), (0, 0))
            + line(t0 + 5, "a", (100, 0.1, 20, 0.5), (1000, 40), (2, 1), (1000, 2000, 100))
            + line(t0 + 10, "a", (100, 0.1, 50, 1.25), (0, 40), (1, 3), (1500, 2000, 200))
            # A switch: the counters restart, and no delta is taken across it.
            + line(t0 + 15, "b", (10, 0.01, 0, 0), (0, 0), (0, 0), (900, 2000, ""))
            + line(t0 + 20, "b", (60, 0.06, 10, 0.2), (500, 50), (1, 0))
            # Nothing for ten minutes; then the router does not answer.
            + line(t0 + 600, "b", (60, 0.06, 10, 0.2)).replace(",1,b,", ",0,,"),
            packed=False,
        )
        minute = self.history.answer(f"from={t0}&to={t0 + 50000}", NOW)
        self.assertEqual(minute["bucket_s"], 60)
        series = minute["series"]
        first = {name: values[0] for name, values in series.items()}
        self.assertEqual(
            first,
            {
                "up": 1,
                # (40*20 + 40*30 + 50*10) / 60, weighted by the tokens of each scrape.
                "generation": 41.7,
                "generation_max": 50.0,
                "generation_busy": round(60 / 1.45, 1),
                # (1000*100 + 500*50) / 150; the scrape without prompt tokens weighs nothing.
                "prompt": 833.3,
                "prompt_max": 1000.0,
                "prompt_busy": 1000.0,
                "generated_tokens": 60,
                "prompt_tokens": 150,
                "running": 2,
                "queued": 3,
                "gpu_memory_mib": 1500,
                "gpu_memory_total_mib": 2000,
                "gpu_power_w": 150.0,
            },
        )
        # The minute of the stopped router: up 0, and no counter or gauge
        # reads as zero.
        later = (t0 + 600 - minute["from"]) // 60
        self.assertEqual(series["up"][later], 0)
        self.assertEqual({values[later] for name, values in series.items() if name != "up"}, {None})
        # A minute without samples is a gap.
        self.assertEqual({values[1] for values in series.values()}, {None})
        self.assertEqual(minute["coverage"], round(2 / len(minute["t"]), 3))
        self.assertTrue(minute["gpu"])
        self.assertEqual(minute["newest_t"], t0 + 600)
        # Profile spans end at the first sample without them; at the last
        # sample before a stop, one interval later.
        self.assertEqual(minute["profiles"], [[t0, t0 + 15, "a"], [t0 + 15, t0 + 25, "b"]])
        raw = self.history.answer(f"from={t0}&to={t0 + 60}", NOW)
        self.assertEqual(raw["series"]["generated_tokens"][:6], [None, 20, 30, None, 10, None])
        self.assertEqual(raw["series"]["generation"][:5], [None, 40.0, 40.0, None, 50.0])
        self.assertEqual(raw["series"]["queued"][:5], [0, 1, 3, 0, 0])
        self.assertEqual(raw["profiles"], [[t0, t0 + 15, "a"], [t0 + 15, t0 + 25, "b"]])
        zoomed = self.history.answer(f"from={t0 + 12}&to={t0 + 22}", NOW)
        self.assertEqual(zoomed["profiles"], [[t0 + 10, t0 + 15, "a"], [t0 + 15, t0 + 22, "b"]])

    def test_spans_go_on_across_a_day_files_edge_but_not_across_an_unload(self) -> None:
        yesterday = TODAY - datetime.timedelta(days=1)
        write(self.directory, yesterday, HEADER + line(MIDNIGHT - 10) + line(MIDNIGHT - 5), packed=True)
        write(
            self.directory,
            TODAY,
            HEADER + line(MIDNIGHT) + line(MIDNIGHT + 5, "") + line(MIDNIGHT + 10) + line(MIDNIGHT + 15),
            packed=False,
        )
        answer = self.history.answer(f"from={MIDNIGHT - 60}&to={MIDNIGHT + 60}", NOW)
        self.assertEqual(
            answer["profiles"], [[MIDNIGHT - 10, MIDNIGHT + 5, "ci-small"], [MIDNIGHT + 10, MIDNIGHT + 20, "ci-small"]]
        )

    def test_malformed_lines_are_skipped_and_never_echoed(self) -> None:
        t0 = MIDNIGHT + 60
        good = line(t0) + line(t0 + 5)
        hostile = [
            line(t0 + 10, "../etc/passwd"),
            line(t0 + 15, "Evil"),
            line(t0 + 20).replace(",1,", ",yes,"),
            line(t0 + 25, counters=("nan", 0, 0, 0)),
            line(t0 + 30, counters=("inf", 0, 0, 0)),
            line(t0 + 35, counters=("1e999", 0, 0, 0)),
            line(t0 + 40, counters=("-5", 0, 0, 0)),
            line(t0 + 45).rstrip("\n") + ",extra\n",
            line(t0 + 50).replace(",", ";"),
            line(t0 - history.DAY),
            line(t0 + 55, gpu=("<script>", "", "")),
            # A full disk can join a partial line to the next one.
            "17964" + line(t0 + 60),
            "\x00\xff" + line(t0 + 65),
        ]
        write(self.directory, TODAY, HEADER + good + "".join(hostile) + line(t0 + 70), packed=False)
        answer = self.history.answer(f"from={t0}&to={t0 + 100}", NOW)
        text = json.dumps(answer)
        for word in ("passwd", "Evil", "yes", "extra", "script", "NaN", "Infinity"):
            self.assertNotIn(word, text)
        self.assertEqual(
            [t for t, up in zip(answer["t"], answer["series"]["up"], strict=True) if up], [t0, t0 + 5, t0 + 70]
        )

    def test_a_header_maps_columns_by_name_and_a_wrong_one_reads_nothing(self) -> None:
        names = ["extra_text", *reversed(collector.COLUMNS)]
        sample = ["not a number", *reversed(line(MIDNIGHT + 5).rstrip("\n").split(","))]
        write(self.directory, TODAY, ",".join(names) + "\n" + ",".join(sample) + "\n", packed=False)
        self.assertEqual(self.history.answer("range=24h", NOW)["newest_t"], MIDNIGHT + 5)
        for header in ("time,up\n", HEADER.replace("time", "Time"), HEADER.rstrip("\n") + ",up\n"):
            write(self.directory, TODAY, header + line(MIDNIGHT + 5), packed=False)
            self.assertIsNone(history.History(self.directory).answer("range=24h", NOW)["newest_t"], header)

    def test_only_regular_day_files_are_read_and_never_through_a_link(self) -> None:
        outside = self.directory.parent / "outside.csv"
        outside.write_text(HEADER + line(MIDNIGHT + 5), encoding="utf-8")
        (self.directory / f"{TODAY.isoformat()}.csv").symlink_to(outside)
        os.mkfifo(self.directory / f"{(TODAY - datetime.timedelta(days=1)).isoformat()}.csv")
        (self.directory / "notes.csv").write_text(HEADER + line(MIDNIGHT + 5), encoding="utf-8")
        (self.directory / "2026-13-01.csv").write_text(HEADER + line(MIDNIGHT + 5), encoding="utf-8")
        self.assertIsNone(self.history.answer("range=24h", NOW)["newest_t"])
        # A linked metrics directory is not read either.
        (self.directory.parent / "linked").symlink_to(self.directory)
        earlier = MIDNIGHT - 2 * history.DAY + 5
        write(self.directory, TODAY - datetime.timedelta(days=2), HEADER + line(earlier), packed=False)
        self.assertEqual(self.history.answer("range=7d", NOW)["newest_t"], earlier)
        self.assertIsNone(history.History(self.directory.parent / "linked").answer("range=7d", NOW)["newest_t"])

    def test_todays_file_is_read_on_from_its_last_complete_line(self) -> None:
        # The collector creates the file, then writes the header with the
        # first sample.
        path = write(self.directory, TODAY, "", packed=False)
        self.assertIsNone(self.history.answer("since=0", NOW)["newest_t"])
        with path.open("a", encoding="utf-8") as stream:
            stream.write(HEADER + line(NOW - 20) + line(NOW - 15))
        self.assertEqual(self.history.answer("since=0", NOW)["newest_t"], NOW - 15)
        day = self.history.days[MIDNIGHT]
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line(NOW - 10) + line(NOW - 5)[:7])
        tail = self.history.answer(f"since={NOW - 15}", NOW)
        self.assertIs(self.history.days[MIDNIGHT], day)
        self.assertEqual((tail["bucket_s"], tail["from"], tail["newest_t"]), (5, NOW - 15, NOW - 10))
        self.assertEqual(tail["series"]["up"], [1, 1, None, None])
        # The half line, finished, is read whole; a line a full disk joined
        # to the next is dropped, and the lines after it are read.
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line(NOW - 5)[7:] + line(NOW)[:5] + line(NOW + 5) + line(NOW + 10))
        tail = self.history.answer(f"since={NOW - 5}", NOW + 10)
        self.assertEqual(tail["series"]["up"], [1, None, None, 1])
        self.assertIs(self.history.days[MIDNIGHT], day)
        # The live tail with a range takes that range's buckets.
        self.assertEqual(self.history.answer(f"range=24h&since={NOW - 5}", NOW + 10)["bucket_s"], 60)
        # A file replaced in place is read again from its start.
        path.unlink()
        write(self.directory, TODAY, HEADER + line(NOW - 30), packed=False)
        self.assertEqual(self.history.answer("range=1h", NOW)["newest_t"], NOW - 30)

    def test_closed_days_are_cached_by_mtime_and_both_files_of_a_day_count_once(self) -> None:
        yesterday = TODAY - datetime.timedelta(days=1)
        start = MIDNIGHT - history.DAY
        packed = write(self.directory, yesterday, HEADER + line(start + 60, gauges=(4, 0)), packed=True)
        self.history.answer("range=7d", NOW)
        day = self.history.days[start]
        self.history.answer("range=30d", NOW)
        self.assertIs(self.history.days[start], day)
        # A clock step can leave samples of a closed day in its CSV file.
        write(self.directory, yesterday, HEADER + line(start + 120, gauges=(6, 0)), packed=False)
        answer = self.history.answer("range=7d", NOW)
        self.assertEqual([value for value in answer["series"]["running"] if value is not None], [6])
        write(self.directory, yesterday, HEADER + line(start + 60, gauges=(9, 0)), packed=True)
        os.utime(packed, ns=(1, 1))
        answer = self.history.answer(f"from={start}&to={start + 300}", NOW)
        self.assertIsNot(self.history.days[start], day)
        self.assertEqual([value for value in answer["series"]["running"] if value is not None], [9, 6])
        # A stop between the collector's gzip replacement and its unlink
        # leaves the same samples in both files: they count once.
        body = HEADER + "".join(line(start + 5 * k, counters=(0, 0, 10 * k, k)) for k in range(4))
        write(self.directory, yesterday, body, packed=True)
        write(self.directory, yesterday, body, packed=False)
        answer = self.history.answer(f"from={start}&to={start + 60}", NOW)
        self.assertEqual(sum(value or 0 for value in answer["series"]["generated_tokens"]), 30)
        self.assertEqual(answer["series"]["up"][:5], [1, 1, 1, 1, None])
        self.assertEqual(answer["profiles"], [[start, start + 20, "ci-small"]])

    def test_a_sample_whose_time_went_back_leaves_spans_in_order_without_overlap(self) -> None:
        t0 = MIDNIGHT + 600
        write(
            self.directory,
            TODAY,
            HEADER
            + line(t0, "a")
            + line(t0 + 5, "b")
            + line(t0, "a")
            + line(t0 + 2, "a")
            + line(t0 - 20, "c")
            + line(t0 - 15, "c"),
            packed=False,
        )
        for query in (f"from={t0 - 60}&to={t0 + 60}", "range=24h"):
            profiles = self.history.answer(query, NOW)["profiles"]
            self.assertEqual(profiles, sorted(profiles))
            self.assertTrue(all(left[1] <= right[0] for left, right in itertools.pairwise(profiles)), profiles)
        # The repeated time is a duplicate; a later span starts where the
        # one before ends.
        self.assertEqual(
            self.history.answer(f"from={t0 - 60}&to={t0 + 60}", NOW)["profiles"],
            [[t0 - 20, t0 - 10, "c"], [t0, t0 + 7, "a"], [t0 + 7, t0 + 10, "b"]],
        )

    def test_a_short_outage_shows_in_a_longer_bucket(self) -> None:
        t0 = MIDNIGHT + 600
        write(
            self.directory,
            TODAY,
            HEADER + line(t0) + line(t0 + 5).replace(",1,ci-small,", ",0,,") + line(t0 + 10) + line(t0 + 60),
            packed=False,
        )
        answer = self.history.answer(f"from={t0}&to={t0 + 50000}", NOW)
        self.assertEqual(answer["series"]["up"][:3], [0, 1, None])

    def test_a_query_outside_the_grammar_is_refused_without_its_text(self) -> None:
        for query in (
            "range=2h",
            "range=1h&range=6h",
            "range=1h&evil=<b>",
            f"from={NOW}",
            f"from={NOW}&to={NOW - 1}",
            f"from=0&to={91 * 86400}",
            "from=1e3&to=2e3",
            f"range=1h&from={NOW}&to={NOW}",
            "since=-1",
            "a&b&c&d",
        ):
            with self.assertRaises(history.QueryError, msg=query) as caught:
                self.history.answer(query, NOW)
            self.assertEqual(str(caught.exception), history.QUERY_ERROR)
        self.assertEqual(self.history.answer(f"since={NOW + 99}", NOW)["from"], NOW)

    def test_answers_are_fast_from_the_caches(self) -> None:
        # Two days at full density (the raw and 1-minute ranges) and 89
        # closed days at one sample per 10 minutes, which fills every
        # 10-minute rollup as a full day does.
        for back in range(91):
            day = TODAY - datetime.timedelta(days=back)
            text = busy_day(calendar.timegm(day.timetuple()), 5 if back < 2 else 600)
            write(self.directory, day, text if back else text[: text.index(f"\n{NOW + 5},") + 1], packed=back > 0)
        self.history.prime()
        for query, limit in (("range=15m", 0.1), ("range=1h", 0.1), ("range=6h", 0.1), ("range=24h", 0.1)):
            with self.subTest(query):
                started = time.perf_counter()
                answer = self.history.answer(query, NOW)
                self.assertLess(time.perf_counter() - started, limit)
                self.assertEqual(answer["coverage"], 1.0)
                self.assertEqual(answer["profiles"], [[answer["from"], NOW, "qwen3-coder-64k"]])
        started = time.perf_counter()
        answer = self.history.answer("range=90d", NOW)
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertGreater(answer["coverage"], 0.98)
        self.assertEqual(answer["series"]["gpu_memory_mib"][-1], 21244)
        self.assertEqual(answer["series"]["generation"][-1], 41.2)


if __name__ == "__main__":
    unittest.main()
