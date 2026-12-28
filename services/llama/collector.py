"""The metrics collector of the llama container (LLM_DASHBOARD=true).

services/llama/entrypoint.sh starts it beside llama-server, on the image's
own python3 and its standard library alone. Every SAMPLE_INTERVAL seconds
it asks the router on 127.0.0.1:8080, in the container's own network
namespace, which profile is loaded (`GET /models`), reads that profile's
counters with `GET /metrics?model=<profile>&autoload=false` (with
autoload=false the router never loads a profile that unloaded in
between), and, when the image has `nvidia-smi`, asks it for the first
GPU's memory and power draw. Each sample is one line appended to the day
file in the metrics directory, the one host directory the container
writes. A finished day is gzipped, and a day file more than
RETENTION_DAYS older than today is deleted. A clock step neither loses
nor deletes a collected day: retention counts from the newest day whose
previous day has a file too, so a clock far ahead deletes nothing, and
samples for a day already gzipped (the clock stepped back over midnight)
are added to its gzip file at the next maintenance.

The day files, as the stats page reads them:

- Names: `YYYY-MM-DD.csv` for a day being written and `YYYY-MM-DD.csv.gz`
  for a finished one, by the UTC date of the samples; a past day can have
  both until the next maintenance, after a clock step. The collector
  writes nothing else to the directory except a `YYYY-MM-DD.csv.gz.tmp`
  while it compresses.
- The first line is the header, COLUMNS joined by commas; every other line
  is one sample with exactly as many fields as the header before it names,
  unquoted: no field can hold a comma, a quote, or a line break. A header
  line starts with a letter, a sample with a digit. A collector whose
  COLUMNS differ from the file's last header (another version wrote it)
  writes its header again before its first sample, so a day file can hold
  several; a reader maps each sample by the header above it.
- `time`: the Unix time the sample started, in whole seconds.
- `up`: `1` when `GET /models` answered, else `0`.
- `profile`: the loaded profile, a name matching PROFILE_RE; empty when the
  router did not answer or has no profile loaded.
- One column per METRICS entry, named without the `llamacpp:` prefix: the
  profile's value as a finite decimal number; empty when no profile is
  loaded, its metrics did not answer, or the line was missing. The
  `_total` columns are counters since the profile's load (they restart at
  zero when it loads again); `prompt_tokens_seconds` and
  `predicted_tokens_seconds` are llama.cpp's speed gauges in tokens per
  second; `requests_processing` and `requests_deferred` are request counts
  at the moment of the scrape; `spec_decode_num_draft_tokens_total` and
  `spec_decode_num_accepted_tokens_total` count the tokens a profile with
  speculative decoding (MTP) drafted and the model accepted (0 without
  it). Day files of a collector before these two columns lack them.
- `gpu_memory_used_mib`, `gpu_memory_total_mib`, `gpu_power_w`: the first
  GPU's memory in use and installed (MiB) and its power draw (W) from
  `nvidia-smi`; empty when the image has no `nvidia-smi`, the query failed,
  or it reported a field as not a number.
"""

from __future__ import annotations

import datetime
import gzip
import http.client
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zlib

ROUTER = "http://127.0.0.1:8080"
SAMPLE_INTERVAL = 5.0
RETENTION_DAYS = 90
# How long a request may take: the router's model list answers at once;
# llama-server answers /metrics between decode steps, and a large profile
# with busy slots can hold one for seconds.
MODELS_TIMEOUT = 2
METRICS_TIMEOUT = 15
GPU_TIMEOUT = 2
BODY_LIMIT = 1024 * 1024
PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
# A Prometheus sample line of llama.cpp: a `llamacpp:` name, at most a
# `position` label, and a plain number. Labelled lines are dropped too.
LINE_RE = re.compile(r"^(llamacpp:[a-z_]+)(\{position=\"\d+\"\})? (-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)$")
# What the stats page draws: the speed gauges, the token counters and the
# seconds spent on them, the request gauges, and the draft counters.
METRICS = (
    "llamacpp:prompt_tokens_seconds",
    "llamacpp:predicted_tokens_seconds",
    "llamacpp:prompt_tokens_total",
    "llamacpp:prompt_seconds_total",
    "llamacpp:tokens_predicted_total",
    "llamacpp:tokens_predicted_seconds_total",
    "llamacpp:requests_processing",
    "llamacpp:requests_deferred",
    "llamacpp:spec_decode_num_draft_tokens_total",
    "llamacpp:spec_decode_num_accepted_tokens_total",
)
GPU_COLUMNS = ("gpu_memory_used_mib", "gpu_memory_total_mib", "gpu_power_w")
COLUMNS = ("time", "up", "profile", *(name.removeprefix("llamacpp:") for name in METRICS), *GPU_COLUMNS)
HEADER = (",".join(COLUMNS) + "\n").encode("ascii")
NVIDIA_SMI_QUERY = ("--query-gpu=memory.used,memory.total,power.draw", "--format=csv,noheader,nounits")
DAY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.csv(\.gz(\.tmp)?)?$")
FILE_FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC

# Requests go to the router directly, never through a proxy variable.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(path: str, timeout: float) -> str | None:
    """The body of a 200 answer from the router, or None."""
    try:
        with OPENER.open(ROUTER + path, timeout=timeout) as response:
            if response.status != 200:
                return None
            return response.read(BODY_LIMIT).decode("utf-8", "replace")
    except (OSError, ValueError, http.client.HTTPException):
        return None


def loaded_profile(body: str) -> str | None:
    """The loaded profile in a `GET /models` answer, the first by name if
    the router ever reports several; only a valid profile name counts."""
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    models = payload.get("data") if isinstance(payload, dict) else None
    names = sorted(
        model["id"]
        for model in (models if isinstance(models, list) else [])
        if isinstance(model, dict)
        and isinstance(model.get("id"), str)
        and PROFILE_RE.fullmatch(model["id"])
        and isinstance(model.get("status"), dict)
        and model["status"].get("value") == "loaded"
    )
    return names[0] if names else None


def keep(body: str) -> dict[str, float]:
    """The METRICS lines of a Prometheus answer whose value is a finite
    number, without labels; every other line is dropped."""
    values = {}
    for line in body.splitlines():
        match = LINE_RE.fullmatch(line.strip())
        if match and match.group(2) is None and match.group(1) in METRICS:
            value = float(match.group(3))
            if math.isfinite(value):
                values[match.group(1)] = value
    return values


def nvidia_smi_command() -> list[str] | None:
    found = shutil.which("nvidia-smi")
    return [found, *NVIDIA_SMI_QUERY] if found else None


def gpu_reading(command: list[str] | None) -> tuple[float | None, ...]:
    """The first GPU's memory used, memory total, and power draw; None for a
    field that is not a finite number, and for all of them when there is no
    command or it fails."""
    if command is None:
        return (None,) * 3
    try:
        run = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=GPU_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return (None,) * 3
    if run.returncode:
        return (None,) * 3
    fields = (run.stdout.splitlines() or [""])[0].split(",")
    return tuple(number(field) for field in (fields + [""] * 3)[:3])


def number(text: str) -> float | None:
    try:
        value = float(text.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def scrape() -> tuple[bool, str | None, dict[str, float]]:
    """Whether the router answered, its loaded profile, and that profile's
    kept metrics."""
    models = get("/models", MODELS_TIMEOUT)
    if models is None:
        return False, None, {}
    profile = loaded_profile(models)
    if profile is None:
        return True, None, {}
    metrics = get(f"/metrics?model={profile}&autoload=false", METRICS_TIMEOUT)
    return True, profile, keep(metrics) if metrics is not None else {}


def text(value: float | None) -> str:
    if value is None:
        return ""
    return str(int(value)) if value.is_integer() and abs(value) < 2**53 else repr(value)


def line(at: float, up: bool, profile: str | None, metrics: dict[str, float], gpu: tuple[float | None, ...]) -> str:
    fields = [str(int(at)), "1" if up else "0", profile or ""]
    fields += [text(metrics.get(name)) for name in METRICS]
    fields += [text(value) for value in gpu]
    return ",".join(fields) + "\n"


def day_of(at: float) -> datetime.date:
    return datetime.datetime.fromtimestamp(at, datetime.UTC).date()


def last_header(content: bytes) -> bytes:
    """The last header line of a day file's content, with its line break."""
    at = content.rfind(b"\ntime,") + 1
    if not at and not content.startswith(b"time,"):
        return b""
    end = content.find(b"\n", at)
    return content[at : end + 1] if end >= 0 else content[at:]


def append(directory: str, day: datetime.date, record: str, check: bool = False) -> None:
    """Append one line to the day's file, the header first in a new file and,
    with `check`, in a file whose last header is not COLUMNS, after a line
    break when the file ends in a torn line; one write, so a reader never
    sees half a line it could misread."""
    path = os.path.join(directory, f"{day.isoformat()}.csv")
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | FILE_FLAGS, 0o600)
    try:
        content = read(path) if check else b""
        header = os.fstat(descriptor).st_size == 0 or (check and last_header(content) != HEADER)
        torn = b"\n" if content and not content.endswith(b"\n") else b""
        os.write(descriptor, (torn + HEADER if header else b"") + record.encode("ascii"))
    finally:
        os.close(descriptor)


def maintain(directory: str, today: datetime.date) -> None:
    """Delete the day files more than RETENTION_DAYS older than the anchor,
    and a compression a stop interrupted; then gzip every earlier day's CSV
    file. The anchor is the newest day, today at most, whose previous day
    has a day file too, or the newest earlier day file within RETENTION_DAYS
    of today: today alone never counts, so one sample with the clock far
    ahead deletes nothing collected, and a stack run on scattered days still
    expires them. Only regular files with a day file's name are touched; one
    that fails does not stop the others, and the first failure is raised at
    the end."""
    with os.scandir(directory) as entries:
        names = sorted(entry.name for entry in entries if entry.is_file(follow_symlinks=False))
    found = []
    for name in names:
        match = DAY_FILE_RE.fullmatch(name)
        try:
            day = datetime.date.fromisoformat(match.group(1)) if match else None
        except ValueError:
            day = None
        if day is not None:
            found.append((day, os.path.join(directory, name), match))
    one = datetime.timedelta(days=1)
    days = {day for day, _path, match in found if not match.group(3)}
    trusted = [day for day in days | {today} if day <= today and day - one in days]
    latest = max((day for day in days if day < today), default=None)
    if latest is not None and today - latest <= datetime.timedelta(days=RETENTION_DAYS):
        trusted.append(latest)
    oldest = max(trusted) - datetime.timedelta(days=RETENTION_DAYS) if trusted else datetime.date.min
    failures = []
    for day, path, match in found:
        if day < oldest or match.group(3):
            attempt(failures, os.unlink, path)
    for day, path, match in found:
        if day >= oldest and not match.group(2) and day < today:
            attempt(failures, compress, path)
    if failures:
        raise failures[0]


def attempt(failures: list[OSError], action, path: str) -> None:
    try:
        action(path)
    except OSError as error:
        failures.append(error)
    except (EOFError, zlib.error) as error:
        failures.append(OSError(f"{path}: {error}"))


def read(path: str) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | FILE_FLAGS)
    with os.fdopen(descriptor, "rb") as source:
        return source.read()


def compress(path: str) -> None:
    """Replace a finished day's CSV file by its gzip file, which appears
    whole or not at all. When the day has a gzip file already, the CSV
    file's samples are added to its lines, without the header, unless they
    end it already (a stop came between the replacement and the unlink)."""
    packed = f"{path}.gz"
    temporary = f"{packed}.tmp"
    content = read(path)
    try:
        earlier = gzip.decompress(read(packed))
    except FileNotFoundError:
        earlier = None
    if earlier is not None:
        # The header goes only when the gzip file's last header is the same.
        samples = content.removeprefix(HEADER) if last_header(earlier) == HEADER else content
        if earlier.endswith(samples):
            content = earlier
        else:
            content = earlier + (b"\n" if earlier and not earlier.endswith(b"\n") else b"") + samples
    target = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | FILE_FLAGS, 0o600)
    with os.fdopen(target, "wb") as output:
        with gzip.GzipFile(fileobj=output, mode="wb", filename="", mtime=0) as stream:
            stream.write(content)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, packed)
    os.unlink(path)


def run(directory: str, clock=time.time, sleep=time.sleep, gpu_command: list[str] | None = None) -> None:
    """Sample every SAMPLE_INTERVAL seconds, on its multiples, until stopped.
    An error is reported once until another takes its place, so a full
    disk does not fill the log as well."""
    maintained = checked = None
    reported = ""

    def report(error: OSError) -> None:
        nonlocal reported
        if str(error) != reported:
            reported = str(error)
            print(f"tokencrate metrics collector: {error}", file=sys.stderr, flush=True)

    while True:
        at = clock()
        day = day_of(at)
        # Once a day: a file that keeps failing is reported once, not on
        # every sample, and tried again the next day.
        if day != maintained:
            maintained = day
            try:
                maintain(directory, day)
            except OSError as error:
                report(error)
        up, profile, metrics = scrape()
        try:
            append(directory, day, line(at, up, profile, metrics, gpu_reading(gpu_command)), day != checked)
            checked = day
            reported = ""
        except OSError as error:
            report(error)
        sleep(SAMPLE_INTERVAL - clock() % SAMPLE_INTERVAL)


def main(arguments: list[str]) -> int:
    if len(arguments) != 1:
        print("usage: collector.py <metrics directory>", file=sys.stderr)
        return 2
    directory = arguments[0]
    if not os.access(directory, os.W_OK | os.X_OK):
        print(f"tokencrate metrics collector: cannot write {directory}; collecting nothing", file=sys.stderr)
        return 1
    run(directory, gpu_command=nvidia_smi_command())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
