"""The model server's history for `stats --serve`: `GET /history` from the
metrics collector's day files (services/llama/collector.py describes them).

A query names a preset range (`range=24h`), a zoom (`from=&to=`, Unix
seconds), or the live tail (`since=<newest_t>`, with `range=` for that
range's buckets, else raw 5-second ones). Its bucket is the smallest rung
of BUCKETS that keeps a range within MAX_POINTS, so each preset gets the
ladder of the stats page's specification (15 min and 1 h raw, 6 h 30 s,
24 h 1 min, 7 d 10 min, 30 d 30 min, 90 d 2 h). The answer is JSON of
numbers and profile names only: bucket starts and one aligned array per
series, `null` for a bucket without samples (a gap, never a zero), the
share of buckets with samples, the newest sample's time, whether the range
has GPU readings, and the loaded profiles as `[start, end, name]` spans
whose edges are the samples that saw a change.

Each day is read once, from its `.csv.gz` file and then its `.csv` file
(a past day can have both until the collector's next maintenance); a
second sample with a time the day already holds is skipped, so samples
in both files count once. A day is kept as 1-minute and 10-minute
rollups, read again when its gzip file's inode, mtime, or size changes or
its CSV file is replaced; a CSV file being written is read on from its
last offset. The raw samples are kept for the newest RAW_DAYS days only;
a zoom into an older day reads its files again. Reads never follow a
link and take regular files only; a line is used only when every field it
is read for is a plain number, `0`/`1`, or a profile name, its time lies
in its file's day, and the header names every column; anything else is
skipped, never echoed.
"""

from __future__ import annotations

import calendar
import contextlib
import datetime
import gzip
import os
import re
import stat
import threading
import urllib.parse
import zlib
from array import array
from pathlib import Path

from ..names import PROFILE_NAME_RE

SAMPLE_INTERVAL = 5
# Two samples further apart are not one stretch: no counter delta and no
# profile span crosses the gap. A slow scrape can delay a sample by its
# timeout (15 s).
MAX_GAP = 60
DAY = 86400
BUCKETS = (5, 30, 60, 600, 1800, 7200)
MAX_POINTS = 1500
RANGES = {"15m": 900, "1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800, "30d": 2592000, "90d": 7776000}
DEFAULT_RANGE = "6h"
# The live tail without a range goes back an hour at most.
TAIL = 3600
RAW_DAYS = 2
# More than a day file can hold (about 1.7 MB a day); the rest is not read.
MAX_FILE_BYTES = 64 * 1024 * 1024
DAY_FILE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\.csv(\.gz)?", re.ASCII)
HEADER_RE = re.compile(r"[a-z_]{1,64}(?:,[a-z_]{1,64}){0,63}", re.ASCII)
NUMBER = r"(?:\d{1,20}(?:\.\d{1,20})?(?:e[+-]?\d{1,2})?)?"
# The columns read, in this order; every other column is matched as any
# short field and never parsed.
COLUMNS = (
    "time",
    "up",
    "profile",
    "prompt_tokens_seconds",
    "predicted_tokens_seconds",
    "prompt_tokens_total",
    "prompt_seconds_total",
    "tokens_predicted_total",
    "tokens_predicted_seconds_total",
    "requests_processing",
    "requests_deferred",
    "gpu_memory_used_mib",
    "gpu_memory_total_mib",
    "gpu_power_w",
)
FIELDS = {"time": r"\d{1,11}", "up": "[01]", "profile": r"[^,\n]{0,128}"}
QUERY_ERROR = "history takes range=15m|1h|6h|24h|7d|30d|90d, from=&to= (Unix seconds, at most 90 days apart), or since="

# One bucket's sums and maxima, in a flat array of SLOTS floats per bucket:
# samples, router down (max, so `up` is the bucket's minimum and a short
# outage shows), samples with counter deltas, the four counter
# deltas, each speed gauge weighted by its token delta with the weight and
# its maximum, the request gauges (max), GPU memory (max), and power (sum
# and count). A maximum of -1 is none: every value read is non-negative.
(N, DOWN, COUNTED, PROMPT_TOKENS, PROMPT_SECONDS, GEN_TOKENS, GEN_SECONDS) = range(7)
(PROMPT_WSUM, PROMPT_W, PROMPT_MAX, GEN_WSUM, GEN_W, GEN_MAX) = range(7, 13)
(RUNNING, QUEUED, GPU_MEMORY, GPU_TOTAL, POWER_SUM, POWER_N) = range(13, 19)
SLOTS = 19
MAXIMA = (DOWN, PROMPT_MAX, GEN_MAX, RUNNING, QUEUED, GPU_MEMORY, GPU_TOTAL)
SUMS = tuple(slot for slot in range(SLOTS) if slot not in MAXIMA)
EMPTY = tuple(-1.0 if slot in MAXIMA else 0.0 for slot in range(SLOTS))


class QueryError(ValueError):
    """A query the endpoint refuses, with a fixed message."""


def merge(target: array, at: int, source, offset: int) -> None:
    for slot in SUMS:
        target[at + slot] += source[offset + slot]
    for slot in MAXIMA:
        if source[offset + slot] > target[at + slot]:
            target[at + slot] = source[offset + slot]


def line_pattern(header: str) -> re.Pattern | None:
    """The pattern of a sample line under `header`, or None when the header
    is not one: comma-separated lowercase names, each once, COLUMNS among
    them."""
    if not HEADER_RE.fullmatch(header):
        return None
    names = header.split(",")
    if len(set(names)) != len(names) or not set(COLUMNS) <= set(names):
        return None
    fields = [f"(?P<{name}>{FIELDS.get(name, NUMBER)})" if name in COLUMNS else r"[^,\n]{0,64}" for name in names]
    return re.compile("^" + ",".join(fields) + "$", re.MULTILINE | re.ASCII)


class Day:
    """One day's samples from its gzip and CSV files: its rollups, its
    profile spans, its newest time, the times it holds (one bit per
    second), and with `raw` its samples' times and slots."""

    def __init__(self, start: int, raw: bool) -> None:
        self.start = start
        self.gz_key: tuple | None = None
        self.csv_inode: int | None = None
        self.offset = 0
        self.patterns: dict[str, re.Pattern | bool] = {}
        self.seen = bytearray(DAY // 8)
        self.previous: tuple | None = None
        self.newest: int | None = None
        self.times: array | None = array("q") if raw else None
        self.raw: array | None = array("d") if raw else None
        self.minutes = array("d", EMPTY * (DAY // 60))
        self.tens = array("d", EMPTY * (DAY // 600))
        self.spans: list[list] = []
        self.open: list | None = None

    def extend(self, directory: int, name: str) -> None:
        """Read the CSV file on from the offset."""
        read = read_bytes(directory, name, self.offset)
        if read is not None:
            self.csv_inode = read[0][0]
            self.offset += len(read[1])
            self.feed(read[1], "csv")

    def feed(self, data: bytes, kind: str) -> None:
        """Take complete lines of one file, its header first."""
        if not data:
            return
        text = data.decode("latin-1")
        pattern = self.patterns.get(kind)
        if pattern is None:
            header, _, text = text.partition("\n")
            pattern = self.patterns[kind] = line_pattern(header) or False
        if not pattern:
            return
        checked = None
        seen = self.seen
        for match in pattern.finditer(text):
            fields = match.group(*COLUMNS)
            second = int(fields[0]) - self.start
            profile = fields[2] or None
            if not 0 <= second < DAY or seen[second >> 3] & (1 << (second & 7)):
                continue
            if profile is not None and profile != checked:
                if not PROFILE_NAME_RE.fullmatch(profile):
                    continue
                checked = profile
            seen[second >> 3] |= 1 << (second & 7)
            values = [float(field) if field else None for field in fields[3:]]
            self.add(self.start + second, fields[1] == "1", profile, values)

    def add(self, t: int, up: bool, profile: str | None, values: list) -> None:
        prompt_speed, generation_speed, *counters = values[:6]
        slots = list(EMPTY)
        slots[N] = 1.0
        slots[DOWN] = 0.0 if up else 1.0
        previous = self.previous
        stretch = previous is not None and 0 < t - previous[0] <= MAX_GAP
        if profile and stretch and previous[1] == profile and previous[2] and None not in counters:
            deltas = [now - before for now, before in zip(counters, previous[2], strict=True)]
            # A counter that went backwards is a restart: the sample adds nothing.
            if min(deltas) >= 0:
                slots[COUNTED] = 1.0
                slots[PROMPT_TOKENS : GEN_SECONDS + 1] = deltas
                for speed, tokens, first in (
                    (prompt_speed, deltas[0], PROMPT_WSUM),
                    (generation_speed, deltas[2], GEN_WSUM),
                ):
                    if speed is not None and tokens > 0:
                        slots[first : first + 3] = [speed * tokens, tokens, speed]
        self.previous = (t, profile, None if None in counters else counters)
        for slot, value in zip((RUNNING, QUEUED, GPU_MEMORY, GPU_TOTAL), values[6:10], strict=True):
            if value is not None:
                slots[slot] = value
        if values[10] is not None:
            slots[POWER_SUM], slots[POWER_N] = values[10], 1.0
        merge(self.minutes, (t - self.start) // 60 * SLOTS, slots, 0)
        merge(self.tens, (t - self.start) // 600 * SLOTS, slots, 0)
        if self.raw is not None:
            self.times.append(t)
            self.raw.extend(slots)
        self.newest = t if self.newest is None else max(self.newest, t)
        # A profile span, [start, end, name, last sample], ends at the first
        # sample without it (last is None: an exact edge), or one interval
        # after its last sample when the samples stop.
        current = self.open
        if current and (current[2] != profile or not stretch):
            self.spans.append([current[0], t, current[2], None] if stretch else self.ended(current))
            current = self.open = None
        if profile:
            if current:
                current[1] = t
            else:
                self.open = [t, t, profile]

    @staticmethod
    def ended(span: list) -> list:
        return [span[0], span[1] + SAMPLE_INTERVAL, span[2], span[1]]

    def profile_spans(self) -> list[list]:
        return [list(span) for span in self.spans] + ([self.ended(self.open)] if self.open else [])


def day_start(name: str) -> int | None:
    match = DAY_FILE_RE.fullmatch(name)
    try:
        day = datetime.date.fromisoformat(match.group(1)) if match else None
    except ValueError:
        return None
    return calendar.timegm(day.timetuple()) if day else None


def read_bytes(directory: int, name: str, offset: int) -> tuple[tuple, bytes] | None:
    """The key and the complete lines from `offset` of a regular day file,
    gzip files decompressed, without following a link; None when it
    cannot be read."""
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except OSError:
        return None
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            return None
        key = (status.st_ino, status.st_mtime_ns, status.st_size)
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            if name.endswith(".gz"):
                with gzip.GzipFile(fileobj=stream) as unpacked:
                    data = unpacked.read(MAX_FILE_BYTES)
            else:
                stream.seek(offset)
                data = stream.read(max(0, MAX_FILE_BYTES - offset))
    except (OSError, EOFError, zlib.error):
        return None
    finally:
        os.close(descriptor)
    return key, data[: data.rfind(b"\n") + 1]


class History:
    """The day files of `directory`, read into Day objects as queries need
    them; one lock covers the cache and each query."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.days: dict[int, Day] = {}
        self.lock = threading.Lock()

    def answer(self, query: str, now: float) -> dict:
        start, end, bucket = window(query, now)
        with self.lock:
            days = self.load(start, end, bucket < 60)
            return aggregate(days, start, end, bucket, self.newest())

    def prime(self) -> None:
        """Read every day file, newest first, one file per lock, so a later
        long range answers from memory."""
        with self.lock:
            dates, recent = self.names()
        for start in sorted(dates, reverse=True):
            with self.lock, self.opened() as directory:
                if directory is not None:
                    self.load_day(directory, start, dates[start], start in recent)

    @contextlib.contextmanager
    def opened(self):
        """The metrics directory's descriptor, opened without following a
        link, or None."""
        try:
            descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            yield None
            return
        try:
            yield descriptor
        finally:
            os.close(descriptor)

    def names(self) -> tuple[dict[int, dict[str, str]], set[int]]:
        """The day files by their day's start (`gz` and `csv`), and the
        starts of the newest RAW_DAYS days. Cached days whose files went are
        dropped, and older days lose their raw samples."""
        dates: dict[int, dict[str, str]] = {}
        try:
            with os.scandir(self.directory) as entries:
                for entry in entries:
                    start = day_start(entry.name)
                    if start is not None and entry.is_file(follow_symlinks=False):
                        dates.setdefault(start, {})["gz" if entry.name.endswith(".gz") else "csv"] = entry.name
        except OSError:
            dates = {}
        recent = set(sorted(dates, reverse=True)[:RAW_DAYS])
        for start in set(self.days) - set(dates):
            del self.days[start]
        for start, day in self.days.items():
            if start not in recent:
                day.times = day.raw = None
        return dates, recent

    def load(self, start: int, end: int, raw: bool) -> list[Day]:
        """The days of [start, end] and the newest day (for newest_t), read
        or brought up to date; with `raw`, a day outside the newest is read
        again for its raw samples, uncached."""
        dates, recent = self.names()
        wanted = {first for first in dates if first + DAY > start and first <= end}
        if dates:
            wanted.add(max(dates))
        days = []
        with self.opened() as directory:
            for first in sorted(wanted) if directory is not None else ():
                day = self.load_day(directory, first, dates[first], first in recent)
                days.append(read_day(directory, first, dates[first], raw=True) if raw and day.raw is None else day)
        return days

    def load_day(self, directory: int, start: int, files: dict[str, str], raw: bool) -> Day:
        day = self.days.get(start)
        status = {}
        for kind, name in files.items():
            with contextlib.suppress(OSError):
                status[kind] = os.stat(name, dir_fd=directory, follow_symlinks=False)
        packed, plain = status.get("gz"), status.get("csv")
        fresh = (
            day is not None
            and (day.raw is not None or not raw)
            and day.gz_key == (packed and (packed.st_ino, packed.st_mtime_ns, packed.st_size))
            and day.csv_inode == (plain and plain.st_ino)
            and (plain is None or plain.st_size >= day.offset)
        )
        if not fresh:
            day = self.days[start] = read_day(directory, start, files, raw)
        elif plain is not None and plain.st_size > day.offset:
            day.extend(directory, files["csv"])
        return day

    def newest(self) -> int | None:
        times = [day.newest for day in self.days.values() if day.newest is not None]
        return max(times) if times else None


def read_day(directory: int, start: int, files: dict[str, str], raw: bool) -> Day:
    day = Day(start, raw)
    if "gz" in files:
        read = read_bytes(directory, files["gz"], 0)
        if read is not None:
            day.gz_key = read[0]
            day.feed(read[1], "gz")
    if "csv" in files:
        day.extend(directory, files["csv"])
    return day


def window(query: str, now: float) -> tuple[int, int, int]:
    """The first and last second and the bucket a query asks for."""
    try:
        pairs = urllib.parse.parse_qsl(query, strict_parsing=bool(query), max_num_fields=3)
    except ValueError:
        raise QueryError(QUERY_ERROR) from None
    params = dict(pairs)
    if len(params) != len(pairs) or not set(params) <= {"range", "from", "to", "since"}:
        raise QueryError(QUERY_ERROR)
    numbers = {}
    for name in ("from", "to", "since"):
        if name in params:
            if not re.fullmatch(r"\d{1,11}", params[name], re.ASCII):
                raise QueryError(QUERY_ERROR)
            numbers[name] = int(params[name])
    if "range" in params and params["range"] not in RANGES:
        raise QueryError(QUERY_ERROR)
    now = int(now)
    if "from" in params or "to" in params:
        start, end = numbers.get("from"), numbers.get("to")
        if len(params) != 2 or start is None or end is None or not 0 <= end - start <= RANGES["90d"]:
            raise QueryError(QUERY_ERROR)
        return start, end, bucket_for(end - start)
    span = RANGES[params.get("range", DEFAULT_RANGE)]
    if "since" in params:
        bucket = bucket_for(span) if "range" in params else SAMPLE_INTERVAL
        return min(now, max(numbers["since"], now - (span if "range" in params else TAIL))), now, bucket
    return now - span, now, bucket_for(span)


def bucket_for(span: int) -> int:
    return next((bucket for bucket in BUCKETS if span <= bucket * MAX_POINTS), BUCKETS[-1])


def aggregate(days: list[Day], start: int, end: int, bucket: int, newest: int | None) -> dict:
    first = start // bucket * bucket
    count = (end // bucket * bucket - first) // bucket + 1
    stop = first + count * bucket
    buckets = array("d", EMPTY * count)
    for day in days:
        if day.start >= stop or day.start + DAY <= first:
            continue
        if bucket < 60:
            if day.raw is None:
                continue
            for index, t in enumerate(day.times):
                if first <= t < stop:
                    merge(buckets, (t - first) // bucket * SLOTS, day.raw, index * SLOTS)
            continue
        resolution, rollup = (600, day.tens) if bucket % 600 == 0 else (60, day.minutes)
        low = max(0, (first - day.start) // resolution)
        high = min(DAY // resolution, (stop - day.start + resolution - 1) // resolution)
        for index in range(low, high):
            if rollup[index * SLOTS + N]:
                merge(buckets, (day.start + index * resolution - first) // bucket * SLOTS, rollup, index * SLOTS)
    rows = [buckets[index * SLOTS : (index + 1) * SLOTS] for index in range(count)]
    filled = [row for row in rows if row[N]]
    return {
        "bucket_s": bucket,
        "from": first,
        "to": end,
        "coverage": round(len(filled) / count, 3),
        "newest_t": newest,
        "gpu": any(row[GPU_MEMORY] >= 0 for row in filled),
        "t": [first + index * bucket for index in range(count)],
        "series": series(rows),
        "profiles": spans(days, first, end),
    }


def series(rows: list) -> dict[str, list]:
    def ratio(row, top: int, bottom: int, digits: int = 1):
        return round(row[top] / row[bottom], digits) if row[N] and row[bottom] > 0 else None

    def peak(row, slot: int, digits: int | None = None):
        return (round(row[slot], digits) if digits else int(row[slot])) if row[slot] >= 0 else None

    def tokens(row, slot: int):
        return int(row[slot]) if row[COUNTED] else None

    return {
        "up": [1 - int(row[DOWN]) if row[N] else None for row in rows],
        "generation": [ratio(row, GEN_WSUM, GEN_W) for row in rows],
        "generation_max": [peak(row, GEN_MAX, 1) for row in rows],
        "generation_busy": [ratio(row, GEN_TOKENS, GEN_SECONDS) for row in rows],
        "prompt": [ratio(row, PROMPT_WSUM, PROMPT_W) for row in rows],
        "prompt_max": [peak(row, PROMPT_MAX, 1) for row in rows],
        "prompt_busy": [ratio(row, PROMPT_TOKENS, PROMPT_SECONDS) for row in rows],
        "generated_tokens": [tokens(row, GEN_TOKENS) for row in rows],
        "prompt_tokens": [tokens(row, PROMPT_TOKENS) for row in rows],
        "running": [peak(row, RUNNING) for row in rows],
        "queued": [peak(row, QUEUED) for row in rows],
        "gpu_memory_mib": [peak(row, GPU_MEMORY) for row in rows],
        "gpu_memory_total_mib": [peak(row, GPU_TOTAL) for row in rows],
        "gpu_power_w": [ratio(row, POWER_SUM, POWER_N) for row in rows],
    }


def spans(days: list[Day], first: int, stop: int) -> list[list]:
    """The profile spans of `days` that overlap [first, stop), in order and
    never overlapping: joined where one day's samples go on in the next;
    after a sample whose time went back, a span starts where the one before
    ends, and is dropped if nothing is left of it."""
    joined: list[list] = []
    for span in sorted((span for day in days for span in day.profile_spans()), key=lambda span: span[:2]):
        last = joined[-1] if joined else None
        goes_on = last and last[3] is not None and 0 < span[0] - last[3] <= MAX_GAP
        if last and last[2] == span[2] and (goes_on or span[0] < last[1]):
            if span[1] > last[1]:
                last[1], last[3] = span[1], span[3]
        elif last and span[0] < last[1]:
            if span[1] > last[1]:
                joined.append([last[1], *span[1:]])
        else:
            joined.append(span)
    return [[max(start, first), min(end, stop), name] for start, end, name, _ in joined if end > first and start < stop]
