"""Read the session proxies' logs into one summary per session.

A filtered or report session's proxy appends one JSON object per forward
request to `LLM_AGENTS_DIR/egress/<project>-<hash>/<session>.jsonl`
(services/egress/squid.conf, `logformat tokencrate`). `read_log` sums one
log: the hosts the proxy forwarded to, the hosts it refused, and the bytes
each way; `read_logs` does so for every log below the agents directory.
The Usage band of the stats page (`stats` and `stats --serve`) shows
them, `allowlists learn` lists the hosts that answered, and a terminal
session prints its own when it ends (`session_lines`). Squid writes
the file, but the hosts in it are whatever the session asked for, so a
line is taken only when it holds exactly the
format's fields, each a string of the shape Squid prints; any other line is
counted as skipped. A log written before the format had `sent` and
`received` holds lines with neither: each is a request whose bytes are
unknown. Each file is opened through
`stats.transcripts.open_transcript` (a regular file below the agents
directory, nothing followed).
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from .stats.report import plural
from .stats.transcripts import open_transcript

# The fields of squid.conf's `logformat tokencrate`, all quoted strings.
# `sent` is %>st (what the session sent: the request with its headers and,
# for a CONNECT, every byte the session sent through the tunnel); `received`
# is %<st (what the proxy sent back: the reply or the refusal page and, for
# a CONNECT, every byte the tunnel delivered). Squid 6.13 counts a tunnel's
# bytes into both (tunnel.cc, TunnelStateData::Connection::dataSent).
FIELDS = ("time", "method", "host", "port", "status", "result", "sent", "received")
# A line of a log written before the format had the byte fields.
UNSIZED_FIELDS = FIELDS[:6]
# A log line is far shorter: no field holds a path, a query, or a header.
LINE_LIMIT = 4096
# Squid prints an empty value as `-`.
SHAPES = {
    "time": re.compile(r"[0-9]{1,12}\.[0-9]{3}"),
    "method": re.compile(r"[A-Z]{1,20}|-"),
    # A name, or an IPv4 or IPv6 literal (refused ones), kept lowercase.
    "host": re.compile(r"[A-Za-z0-9_.:\[\]-]{1,255}"),
    "port": re.compile(r"[0-9]{1,5}|-"),
    "status": re.compile(r"[0-9]{3}|-"),
    "result": re.compile(r"[A-Z_]{1,40}|-"),
    "sent": re.compile(r"[0-9]{1,15}|-"),
    "received": re.compile(r"[0-9]{1,15}|-"),
}
# A project's directory below `egress`: agenthome.agent_home_name.
PROJECT_RE = re.compile(r"(.+)-[0-9a-f]{12}")
# A log's name: the session container's name without `tokencrate-`.
SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
# The most hosts a session's terminal summary names in each list.
SUMMARY_HOSTS = 10


@dataclass(frozen=True)
class Entry:
    """One forward request: when, which host, whether the proxy refused it,
    the bytes each way (None when the line has no byte fields), and the
    status Squid logged (`-` for none)."""

    time: float
    host: str
    refused: bool
    sent: int | None
    received: int | None
    status: str = "-"

    @property
    def served(self) -> bool:
        """Whether the host answered with success or a redirect: 2xx or
        3xx (a CONNECT's 200 is the tunnel opening), and no refusal."""
        return not self.refused and self.status[:1] in ("2", "3")


@dataclass
class Summary:
    """One session's log: its project and name, its first and last request
    (epoch seconds), the bytes through the proxy per host it forwarded to,
    the refused requests per host, the requests per host that were
    `served`, the totals, the requests whose bytes are unknown (in neither
    total), and the lines skipped."""

    project: str
    session: str
    first_at: float | None = None
    last_at: float | None = None
    reached: Counter[str] = field(default_factory=Counter)
    refused: Counter[str] = field(default_factory=Counter)
    served: Counter[str] = field(default_factory=Counter)
    sent: int = 0
    received: int = 0
    requests: int = 0
    unsized: int = 0
    skipped: int = 0

    @property
    def sized(self) -> bool:
        """Whether a request in the log has its bytes recorded."""
        return self.requests > self.unsized

    def add(self, entry: Entry) -> None:
        self.requests += 1
        self.unsized += entry.sent is None
        self.first_at = entry.time if self.first_at is None else min(self.first_at, entry.time)
        self.last_at = entry.time if self.last_at is None else max(self.last_at, entry.time)
        if entry.refused:
            self.refused[entry.host] += 1
        else:
            self.reached[entry.host] += (entry.sent or 0) + (entry.received or 0)
            if entry.served:
                self.served[entry.host] += 1
        self.sent += entry.sent or 0
        self.received += entry.received or 0


def parse_line(line: str) -> Entry | None:
    """One log line as an entry; None for anything but one JSON object with
    exactly the format's fields, or all but both byte fields, in the shapes
    Squid prints. A request is refused when Squid's result says so
    (TCP_DENIED: a rule refused it); an answer the host gave, a 403
    included, is a reached host's."""
    if len(line) > LINE_LIMIT:
        return None
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or set(value) not in (set(FIELDS), set(UNSIZED_FIELDS)):
        return None
    if not all(isinstance(value[name], str) and SHAPES[name].fullmatch(value[name]) for name in value):
        return None
    if value["host"] == "-":
        return None
    return Entry(
        time=float(value["time"]),
        host=value["host"].lower(),
        refused="DENIED" in value["result"],
        sent=byte_count(value.get("sent")),
        received=byte_count(value.get("received")),
        status=value["status"],
    )


def byte_count(value: str | None) -> int | None:
    """A byte field's count: None for a line without it, 0 for `-`."""
    if value is None:
        return None
    return 0 if value == "-" else int(value)


def read_log(path: Path, root: Path, since: float | None = None, start: int = 0) -> Summary | None:
    """The summary of the log at `path`, counting requests at or after
    `since` in the lines from byte `start` on; None for a file
    `open_transcript` refuses (not a regular file below `root`, the
    resolved agents directory) and for a path that is not
    `<project>-<hash>/<session>.jsonl`. A last line without its newline is
    one Squid is still writing and is left out."""
    read = read_from(path, root, since, start=start)
    return read[0] if read else None


def read_from(
    path: Path, root: Path, since: float | None, previous: tuple[Summary, int] | None = None, start: int = 0
) -> tuple[Summary, int] | None:
    """`read_log` from where an earlier read of the same file stopped:
    `previous` is that read's summary and the byte offset after its last
    whole line, and neither is changed; without it, from byte `start`.
    Returns the summary and the new offset. A line longer than LINE_LIMIT
    is skipped whole."""
    project, session = PROJECT_RE.fullmatch(path.parent.name), path.name.removesuffix(".jsonl")
    if not project or not path.name.endswith(".jsonl") or not SESSION_RE.fullmatch(session):
        return None
    if previous:
        summary = replace(
            previous[0],
            reached=Counter(previous[0].reached),
            refused=Counter(previous[0].refused),
            served=Counter(previous[0].served),
        )
        offset = previous[1]
    else:
        summary, offset = Summary(project.group(1), session), start
    try:
        with open_transcript(path, root) as handle:
            stream = handle.buffer
            stream.seek(offset)
            while raw := stream.readline(LINE_LIMIT + 2):
                length = len(raw)
                while not raw.endswith(b"\n") and length > LINE_LIMIT + 1:
                    # An overlong line: its rest is part of it, not a line.
                    raw = stream.readline(LINE_LIMIT + 2)
                    length += len(raw)
                    if not raw:
                        break
                if not raw.endswith(b"\n"):
                    break
                offset += length
                entry = (
                    parse_line(raw.decode("utf-8", errors="replace").rstrip("\n")) if length <= LINE_LIMIT + 1 else None
                )
                if entry is None:
                    summary.skipped += bool(raw.strip()) or length > LINE_LIMIT + 1
                elif since is None or entry.time >= since:
                    summary.add(entry)
    except OSError:
        return None
    return summary, offset


@dataclass
class Cached:
    """What `read_logs` keeps of one log between calls: the file's identity
    and the scope it was read for, its size and change time then, and the
    read."""

    identity: tuple[int, int, float | None]
    size: int
    mtime_ns: int
    read: tuple[Summary, int]


def read_logs(agents_dir: Path, since: float | None = None, cache: dict[Path, Cached] | None = None) -> list[Summary]:
    """The summary of every session log below `agents_dir/egress` with a
    request at or after `since`, the newest first; a log whose file was
    last written before `since` is not opened. With `cache` (one dict per
    caller, kept between calls), a log whose inode, size, and change time
    are unchanged is not opened again, and one that grew is read from
    where the last read stopped: the logs are append-only."""
    root = Path(os.path.realpath(agents_dir))
    summaries = []
    for path in (agents_dir / "egress").glob("*/*.jsonl"):
        try:
            info = path.lstat()
        except OSError:
            continue
        if since is not None and info.st_mtime < since:
            continue
        identity = (info.st_dev, info.st_ino, since)
        known = cache.get(path) if cache is not None else None
        if known and known.identity == identity and (known.size, known.mtime_ns) == (info.st_size, info.st_mtime_ns):
            read: tuple[Summary, int] | None = known.read
        else:
            grew = known and known.identity == identity and info.st_size >= known.read[1]
            read = read_from(path, root, since, known.read if grew else None)
            if cache is not None:
                if read:
                    cache[path] = Cached(identity, info.st_size, info.st_mtime_ns, read)
                else:
                    cache.pop(path, None)
        if read and read[0].requests:
            summaries.append(read[0])
    return sorted(summaries, key=lambda summary: (-(summary.last_at or 0), summary.project, summary.session))


def size_text(count: int) -> str:
    """A byte count in decimal units: `512 B`, `12.3 kB`, `4.1 MB`."""
    if count < 1000:
        return f"{count:,} B"
    value, unit = count / 1000, "kB"
    for larger in ("MB", "GB"):
        # Compared as printed: 999.95 kB prints as 1.0 MB, not 1,000.0 kB.
        if round(value, 1) < 1000:
            break
        value, unit = value / 1000, larger
    return f"{value:,.1f} {unit}"


def host_lines(counts: Counter[str], value: Callable[[int], str], limit: int) -> list[str]:
    """The hosts of `counts`, the largest first and then by name, at most
    `limit` of them with `value` of each count, then how many more."""
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    shown = ranked[:limit]
    width = min(max(len(host) for host, _ in shown), 40)
    lines = [f"    {host.ljust(width)}  {value(count)}".rstrip() for host, count in shown]
    if len(ranked) > limit:
        lines.append(f"    and {plural(len(ranked) - limit, 'more host')}")
    return lines


def session_lines(summary: Summary | None, path: Path, limit: int = SUMMARY_HOSTS) -> list[str]:
    """What a terminal session prints about its proxy log when it ends:
    the bytes each way, the hosts reached with their bytes, the largest
    first, and the hosts refused with their requests, the most first, at
    most `limit` of each, then the log's path; one line when the log holds
    no request or could not be read (`summary` None). A log that records
    no bytes says so, as the stats page does."""
    if summary is None:
        return [f"TokenCrate: this session's proxy log could not be read: {path}"]
    if not summary.requests:
        return [f"TokenCrate: this session sent no request through its proxy (log: {path})"]
    if not summary.sized:
        sizes, value = "bytes not recorded", lambda _count: ""
    else:
        sizes, value = f"{size_text(summary.sent)} sent and {size_text(summary.received)} received", size_text
        if summary.unsized:
            sizes += f" ({plural(summary.unsized, 'request')} without bytes recorded)"
    lines = [f"TokenCrate: this session's egress through its proxy, {sizes}:"]
    lines.append(f"  reached {plural(len(summary.reached), 'host')}" + (":" if summary.reached else ""))
    lines += host_lines(summary.reached, value, limit) if summary.reached else []
    refused = sum(summary.refused.values())
    lines.append(
        f"  refused {plural(len(summary.refused), 'host')}" + (f", {plural(refused, 'request')}:" if refused else "")
    )
    lines += host_lines(summary.refused, lambda count: plural(count, "request"), limit) if refused else []
    if summary.skipped:
        lines.append(f"  {plural(summary.skipped, 'line')} of the log not in the proxy's format, skipped")
    return [*lines, f"  log: {path}"]
