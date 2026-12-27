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
share of buckets with samples, the newest sample's time and profile,
whether the range has GPU readings, the loaded profiles as `[start, end,
name]` spans whose edges are the samples that saw a change, one row per
profile of the range (`profile_table`), and the range's takeaway as one
sentence of those numbers and names. `draft_acceptance` is the share of
drafted tokens the model accepted (MTP), null where nothing was drafted
or the day files predate the draft counters.

Speeds are llama.cpp's token counters over its own busy seconds
(Δ`tokens_predicted_total` / Δ`tokens_predicted_seconds_total`): its speed
gauges reset on every `/metrics` read, so a second reader would skew them.
A bucket or minute with under MIN_BUSY_S busy seconds has no speed (null).
llama.cpp (b13709) prints the seconds counters with six significant digits,
in steps of 0.1 s from 10,000 busy seconds since the load and of 1 s from
100,000, so a short bucket's speed scatters around the true one there.
A profile's row is read from the 1-minute rollups of the minutes that saw
that profile and no other (a minute with a switch between two profiles
counts for neither; samples without a profile, as before a load, do not
split a minute);
its speed percentiles weigh each minute by its busy seconds. A range read
from raw samples (bucket under a minute) rolls up only the samples inside
it, so a range's edge minutes count for their part alone.

Each day is read once, from its `.csv.gz` file and then its `.csv` file
(a past day can have both until the collector's next maintenance); a
second sample with a time the day already holds is skipped, so samples
in both files count once. A day is kept as 1-minute and 10-minute
rollups, read again when its gzip file's inode, mtime, or size changes or
its CSV file is replaced; a CSV file being written is read on from its
last offset. The raw samples are kept for the newest RAW_DAYS days only;
a zoom into an older day reads its files again. Reads never follow a
link and take regular files only. A file's first line is a header, and
so is every later line of names alone that line_pattern takes (any other
is skipped alone); the samples below a header are mapped by its names. A
sample is used only when every field it is read for or CHECKED is a plain
number, `0`/`1`, or a profile name, its time lies in its file's day, and
the header above it names every column of COLUMNS; anything else is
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
import time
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
# A speed needs this many busy seconds: llama.cpp times a 1-token request
# at microseconds (2 tokens over 2e-06 s read 1,000,000 tokens/s), and
# 0.1 s is under one token at any speed measured.
MIN_BUSY_S = 0.1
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
# The columns read, in this order; DRAFTS are read when the header names
# them; CHECKED must be numbers too; any other column is matched as any
# short field and never parsed.
COLUMNS = (
    "time",
    "up",
    "profile",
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
DRAFTS = ("spec_decode_num_draft_tokens_total", "spec_decode_num_accepted_tokens_total")
CHECKED = ("prompt_tokens_seconds", "predicted_tokens_seconds")
# Where a header line starts: a line of names only, never a sample's.
HEADER_LINE_RE = re.compile(r"^(?=[a-z_]{1,64}(?:,[a-z_]{1,64}){0,63}$)", re.MULTILINE | re.ASCII)
FIELDS = {"time": r"\d{1,11}", "up": "[01]", "profile": r"[^,\n]{0,128}"}
QUERY_ERROR = "history takes range=15m|1h|6h|24h|7d|30d|90d, from=&to= (Unix seconds, at most 90 days apart), or since="

# One bucket's sums and maxima, in a flat array of SLOTS floats per bucket:
# samples, router down (max, so `up` is the bucket's minimum and a short
# outage shows), samples with counter deltas, the four counter deltas, the
# request gauges (max), samples with a queue, GPU memory (max), power
# (sum and count), and the draft counters' deltas (drafted, accepted). A
# maximum of -1 is none: every value read is non-negative.
(N, DOWN, COUNTED, PROMPT_TOKENS, PROMPT_SECONDS, GEN_TOKENS, GEN_SECONDS) = range(7)
(RUNNING, QUEUED, QUEUED_N, GPU_MEMORY, GPU_TOTAL, POWER_SUM, POWER_N) = range(7, 14)
(DRAFTED, ACCEPTED) = range(14, 16)
SLOTS = 16
MAXIMA = (DOWN, RUNNING, QUEUED, GPU_MEMORY, GPU_TOTAL)
SUMS = tuple(slot for slot in range(SLOTS) if slot not in MAXIMA)
EMPTY = tuple(-1.0 if slot in MAXIMA else 0.0 for slot in range(SLOTS))
NO_SAMPLE, NO_PROFILE, MIXED = -1, -2, -3


class QueryError(ValueError):
    """A query the endpoint refuses, with a fixed message."""


def merge(target: array, at: int, source, offset: int) -> None:
    for slot in SUMS:
        target[at + slot] += source[offset + slot]
    for slot in MAXIMA:
        if source[offset + slot] > target[at + slot]:
            target[at + slot] = source[offset + slot]


def line_pattern(header: str) -> tuple[re.Pattern, tuple[str, ...]] | None:
    """The pattern of a sample line under `header` and the columns it reads,
    or None when the header is not one: comma-separated lowercase names,
    each once, COLUMNS among them."""
    if not HEADER_RE.fullmatch(header):
        return None
    names = header.split(",")
    if len(set(names)) != len(names) or not set(COLUMNS) <= set(names):
        return None
    read = COLUMNS + DRAFTS if set(DRAFTS) <= set(names) else COLUMNS
    fields = [
        f"(?P<{name}>{FIELDS.get(name, NUMBER)})" if name in read else NUMBER if name in CHECKED else r"[^,\n]{0,64}"
        for name in names
    ]
    return re.compile("^" + ",".join(fields) + "$", re.MULTILINE | re.ASCII), read


class Day:
    """One day's samples from its gzip and CSV files: its rollups, its
    profile spans, each minute's profile, its newest time and profile, the
    times it holds (one bit per second), and with `raw` its samples' times
    and slots."""

    def __init__(self, start: int, raw: bool) -> None:
        self.start = start
        self.gz_key: tuple | None = None
        self.csv_inode: int | None = None
        self.offset = 0
        self.patterns: dict[str, tuple | bool] = {}
        self.seen = bytearray(DAY // 8)
        self.previous: tuple | None = None
        self.newest: int | None = None
        self.newest_profile: str | None = None
        # Each minute's profile as an index into `names`, or one of NO_SAMPLE,
        # NO_PROFILE (samples of none only), and MIXED (samples of more than
        # one profile); `joined` merges a sample's tag in.
        self.names: list[str] = []
        self.tags = array("h", [NO_SAMPLE]) * (DAY // 60)
        self.times: array | None = array("q") if raw else None
        self.raw: array | None = array("d") if raw else None
        self.raw_tags: array | None = array("h") if raw else None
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
        """Take complete lines of one file: its first line is a header, and
        every later valid header maps the samples below it."""
        if not data:
            return
        for index, piece in enumerate(HEADER_LINE_RE.split(data.decode("latin-1"))):
            if not piece:
                continue
            if index or kind not in self.patterns:
                # A later line of names that is no header is skipped alone.
                header, _, piece = piece.partition("\n")
                self.patterns[kind] = line_pattern(header) or self.patterns.get(kind, False)
            if self.patterns[kind]:
                self.take(piece, *self.patterns[kind])

    def take(self, text: str, pattern: re.Pattern, read: tuple[str, ...]) -> None:
        """Add the samples of `text` that match `pattern`."""
        missing = [None] * (len(COLUMNS) + len(DRAFTS) - len(read))
        checked = None
        seen = self.seen
        for match in pattern.finditer(text):
            fields = match.group(*read)
            second = int(fields[0]) - self.start
            profile = fields[2] or None
            if not 0 <= second < DAY or seen[second >> 3] & (1 << (second & 7)):
                continue
            if profile is not None and profile != checked:
                if not PROFILE_NAME_RE.fullmatch(profile):
                    continue
                checked = profile
            seen[second >> 3] |= 1 << (second & 7)
            values = [float(field) if field else None for field in fields[3:]] + missing
            self.add(self.start + second, fields[1] == "1", profile, values)

    def add(self, t: int, up: bool, profile: str | None, values: list) -> None:
        counters, drafts = values[:4], values[9:11]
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
            # Drafted and accepted tokens, from the same two samples.
            if previous[3] and None not in drafts:
                deltas = [now - before for now, before in zip(drafts, previous[3], strict=True)]
                if min(deltas) >= 0:
                    slots[DRAFTED], slots[ACCEPTED] = deltas
        self.previous = (t, profile, None if None in counters else counters, None if None in drafts else drafts)
        for slot, value in zip((RUNNING, QUEUED, GPU_MEMORY, GPU_TOTAL), values[4:8], strict=True):
            if value is not None:
                slots[slot] = value
        slots[QUEUED_N] = 1.0 if slots[QUEUED] > 0 else 0.0
        if values[8] is not None:
            slots[POWER_SUM], slots[POWER_N] = values[8], 1.0
        minute = (t - self.start) // 60
        merge(self.minutes, minute * SLOTS, slots, 0)
        tag = self.tag(profile)
        self.tags[minute] = joined(self.tags[minute], tag)
        merge(self.tens, (t - self.start) // 600 * SLOTS, slots, 0)
        if self.raw is not None:
            self.times.append(t)
            self.raw.extend(slots)
            self.raw_tags.append(tag)
        if self.newest is None or t >= self.newest:
            self.newest, self.newest_profile = t, profile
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

    def newest_until(self, latest: float) -> tuple[int, str | None] | None:
        """The time and profile of the newest sample up to `latest`. Only the
        day of `latest` can hold later ones, and it keeps its raw samples."""
        if self.newest is None:
            return None
        if self.newest <= latest:
            return self.newest, self.newest_profile
        samples = zip(self.times or (), self.raw_tags or (), strict=True)
        t, tag = max((sample for sample in samples if sample[0] <= latest), default=(None, NO_PROFILE))
        return None if t is None else (t, self.names[tag] if tag >= 0 else None)

    def tag(self, profile: str | None) -> int:
        if profile is None:
            return NO_PROFILE
        if profile not in self.names:
            self.names.append(profile)
        return self.names.index(profile)

    @staticmethod
    def ended(span: list) -> list:
        return [span[0], span[1] + SAMPLE_INTERVAL, span[2], span[1]]

    def profile_spans(self) -> list[list]:
        return [list(span) for span in self.spans] + ([self.ended(self.open)] if self.open else [])


def joined(tag: int, new: int) -> int:
    """A minute's tag after one more sample's: a profile's samples and
    samples without a profile make that profile's minute (no counter delta
    is taken across them, so the minute's tokens are the profile's); two
    profiles make it MIXED."""
    if tag in (NO_SAMPLE, NO_PROFILE):
        return new
    return tag if new in (tag, NO_PROFILE) else MIXED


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
            # A sample dated later is from a clock that ran ahead, and says
            # nothing about now.
            latest = now + SAMPLE_INTERVAL
            days = self.load(start, end, bucket < 60, latest)
            return aggregate(days, start, end, bucket, self.newest(latest))

    def prime(self) -> None:
        """Read every day file, newest first, one file per lock, so a later
        long range answers from memory."""
        with self.lock:
            dates, recent = self.names(time.time())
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

    def names(self, latest: float) -> tuple[dict[int, dict[str, str]], set[int]]:
        """The day files by their day's start (`gz` and `csv`), and the
        starts of the newest RAW_DAYS days up to `latest`. Cached days whose
        files went are dropped, and the other days lose their raw samples."""
        dates: dict[int, dict[str, str]] = {}
        try:
            with os.scandir(self.directory) as entries:
                for entry in entries:
                    start = day_start(entry.name)
                    if start is not None and entry.is_file(follow_symlinks=False):
                        dates.setdefault(start, {})["gz" if entry.name.endswith(".gz") else "csv"] = entry.name
        except OSError:
            dates = {}
        recent = set(sorted((start for start in dates if start <= latest), reverse=True)[:RAW_DAYS])
        for start in set(self.days) - set(dates):
            del self.days[start]
        for start, day in self.days.items():
            if start not in recent:
                day.times = day.raw = day.raw_tags = None
        return dates, recent

    def load(self, start: int, end: int, raw: bool, latest: float) -> list[Day]:
        """The days of [start, end] and the newest day up to `latest` (for
        newest_t), read or brought up to date; with `raw`, a day outside the
        newest is read again for its raw samples, uncached."""
        dates, recent = self.names(latest)
        wanted = {first for first in dates if first + DAY > start and first <= end}
        if recent:
            wanted.add(max(recent))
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

    def newest(self, latest: float) -> tuple[int | None, str | None]:
        """The time and profile of the newest sample up to `latest`."""
        found = [day.newest_until(latest) for day in self.days.values() if day.start <= latest]
        return max((sample for sample in found if sample), key=lambda sample: sample[0], default=(None, None))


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


def aggregate(days: list[Day], start: int, end: int, bucket: int, newest: tuple[int | None, str | None]) -> dict:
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
    profiles = spans(days, first, end)
    table = profile_table(days, first, stop, profiles, bucket < 60)
    return {
        "bucket_s": bucket,
        "from": first,
        "to": end,
        "coverage": round(len(filled) / count, 3),
        "newest_t": newest[0],
        "newest_profile": newest[1],
        "gpu": any(row[GPU_MEMORY] >= 0 for row in filled),
        "t": [first + index * bucket for index in range(count)],
        "series": series(rows),
        "profiles": profiles,
        "profile_table": table,
        "takeaway": takeaway(filled, table),
    }


def series(rows: list) -> dict[str, list]:
    def ratio(row, top: int, bottom: int, digits: int = 1):
        return round(row[top] / row[bottom], digits) if row[N] and row[bottom] > 0 else None

    def speed(row, top: int, bottom: int):
        return round(row[top] / row[bottom], 1) if row[N] and row[bottom] >= MIN_BUSY_S else None

    def peak(row, slot: int):
        return int(row[slot]) if row[slot] >= 0 else None

    def tokens(row, slot: int):
        return int(row[slot]) if row[COUNTED] else None

    return {
        "up": [1 - int(row[DOWN]) if row[N] else None for row in rows],
        "generation_busy": [speed(row, GEN_TOKENS, GEN_SECONDS) for row in rows],
        "prompt_busy": [speed(row, PROMPT_TOKENS, PROMPT_SECONDS) for row in rows],
        "generated_tokens": [tokens(row, GEN_TOKENS) for row in rows],
        "prompt_tokens": [tokens(row, PROMPT_TOKENS) for row in rows],
        "running": [peak(row, RUNNING) for row in rows],
        "queued": [peak(row, QUEUED) for row in rows],
        "gpu_memory_mib": [peak(row, GPU_MEMORY) for row in rows],
        "gpu_memory_total_mib": [peak(row, GPU_TOTAL) for row in rows],
        "gpu_power_w": [ratio(row, POWER_SUM, POWER_N) for row in rows],
        "draft_acceptance": [ratio(row, ACCEPTED, DRAFTED, 3) for row in rows],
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


def weighted_percentile(points: list[tuple[float, float]], share: float) -> float | None:
    """The value below which `share` of the points' weight lies; points are
    (value, weight)."""
    points = sorted(points)
    total = sum(weight for _, weight in points)
    reached = 0.0
    for value, weight in points:
        reached += weight
        if reached >= share * total:
            return round(value, 1)
    return None


def minutes_in(day: Day, first: int, stop: int, raw: bool):
    """Each minute of `day` in [first, stop) as (tag, rollup, offset): its
    1-minute rollup, or with `raw` a rollup of its raw samples inside the
    range alone, so an edge minute counts only its part."""
    if not raw:
        for index in range(max(0, (first - day.start) // 60), min(DAY // 60, (stop - day.start + 59) // 60)):
            yield day.tags[index], day.minutes, index * SLOTS
        return
    if day.raw is None:
        return
    rolled: dict[int, list] = {}
    for index, t in enumerate(day.times):
        if first <= t < stop:
            tag, minute = day.raw_tags[index], (t - day.start) // 60
            entry = rolled.get(minute)
            if entry is None:
                entry = rolled[minute] = [tag, array("d", EMPTY)]
            else:
                entry[0] = joined(entry[0], tag)
            merge(entry[1], 0, day.raw, index * SLOTS)
    for minute in sorted(rolled):
        yield rolled[minute][0], rolled[minute][1], 0


def profile_table(days: list[Day], first: int, stop: int, profiles: list[list], raw: bool = False) -> list[dict]:
    """One row per profile loaded in [first, stop), the longest loaded
    first: time loaded (from the spans), tokens generated, generation speed
    p50 and p90, prompt speed p50, the time requests queued, the highest
    GPU memory, and the draft acceptance, from the minutes that saw that
    profile and no other (`minutes_in`, `joined`)."""
    rows: dict[str, dict] = {}
    for start, end, name in profiles:
        row = rows.setdefault(
            name,
            {
                "name": name,
                "loaded_s": 0,
                "tokens": 0,
                "gen": [],
                "prompt": [],
                "queued": 0.0,
                "gpu": -1.0,
                "drafted": 0.0,
                "accepted": 0.0,
            },
        )
        row["loaded_s"] += end - start
    for day in days:
        if day.start >= stop or day.start + DAY <= first:
            continue
        names = day.names
        for tag, minutes, at in minutes_in(day, first, stop, raw):
            if tag < 0 or names[tag] not in rows:
                continue
            row = rows[names[tag]]
            if minutes[at + GEN_SECONDS] >= MIN_BUSY_S:
                row["gen"].append((minutes[at + GEN_TOKENS] / minutes[at + GEN_SECONDS], minutes[at + GEN_SECONDS]))
            if minutes[at + PROMPT_SECONDS] >= MIN_BUSY_S:
                row["prompt"].append(
                    (minutes[at + PROMPT_TOKENS] / minutes[at + PROMPT_SECONDS], minutes[at + PROMPT_SECONDS])
                )
            row["tokens"] += minutes[at + GEN_TOKENS]
            row["queued"] += minutes[at + QUEUED_N]
            row["gpu"] = max(row["gpu"], minutes[at + GPU_MEMORY])
            row["drafted"] += minutes[at + DRAFTED]
            row["accepted"] += minutes[at + ACCEPTED]
    return [
        {
            "name": row["name"],
            "loaded_s": row["loaded_s"],
            "generated_tokens": int(row["tokens"]),
            "generation_p50": weighted_percentile(row["gen"], 0.5),
            "generation_p90": weighted_percentile(row["gen"], 0.9),
            "prompt_p50": weighted_percentile(row["prompt"], 0.5),
            "queued_s": int(row["queued"]) * SAMPLE_INTERVAL,
            "gpu_memory_max_mib": int(row["gpu"]) if row["gpu"] >= 0 else None,
            "draft_acceptance": round(row["accepted"] / row["drafted"], 3) if row["drafted"] > 0 else None,
        }
        for row in sorted(rows.values(), key=lambda row: -row["loaded_s"])
    ]


def duration_text(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def takeaway(filled: list, table: list[dict]) -> str:
    """The range in one sentence: each profile's median generation speed
    while a request ran (the three longest loaded), how long requests
    queued, and the GPU memory peak."""
    if not filled:
        return ""
    speeds = [(row["name"], row["generation_p50"]) for row in table if row["generation_p50"] is not None]
    if not speeds:
        generated = any(row["generated_tokens"] for row in table)
        short = "No request in this range ran long enough to time."
        parts = [short if generated else "No request finished in this range."]
    else:
        first, *others = speeds[:3]
        text = f"While a request ran, {first[0]} generated {first[1]:,.0f} tokens/s (median)"
        if others:
            text += "".join(f", {name} {speed:,.0f}" for name, speed in others[:-1])
            text += f" and {others[-1][0]} {others[-1][1]:,.0f}"
        more = len(speeds) - 3
        parts = [text + (f"; {more} more in the table." if more > 0 else ".")]
    queued = sum(row[QUEUED_N] for row in filled) * SAMPLE_INTERVAL
    parts.append(f"Requests queued for {duration_text(queued)} in all" if queued else "No request queued")
    memory = max(row[GPU_MEMORY] for row in filled)
    if memory >= 0:
        total = max(row[GPU_TOTAL] for row in filled)
        size = f" of {total / 1024:,.1f}" if total > 0 else ""
        parts[-1] += f"; GPU memory peaked at {memory / 1024:,.1f}{size} GiB."
    else:
        parts[-1] += "."
    return " ".join(parts)
