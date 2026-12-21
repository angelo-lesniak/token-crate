#!/usr/bin/env python3
"""Contract test of the session egress summary on the engine bin/tokencrate
selects, with no model server.

A terminal session in report mode (`agent pi --egress report --cloud`, on a
dummy keys file, held open by pi's RPC mode) reaches one host and is
refused a public name of a loopback address. When it ends, its stderr
names both and its proxy log, and its stdout, which an RPC client reads,
holds none of the summary. It needs the network, LLM_MODEL_SERVER is set
to false for its commands, and it removes the scratch project, its agent
home, and its proxy logs after copying them to `--logs`.

Run it on each engine (Docker Engine with CONTAINER_ENGINE=docker
DOCKER_CONTEXT=default):

    python3 tests/egress_summary.py [--features names] [--logs directory]

The status is 1 when an expectation failed. The module name keeps it out
of the `test_*` discovery of the static gate.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.egress_filter import PROXY_STATUS, Verdict  # noqa: E402
from tests.egress_learn import START_TIMEOUT, Run  # noqa: E402

REACHED = ("example.com", "https://example.com/")
# A public name of 127.0.0.1, which every session's proxy refuses.
REFUSED = ("localtest.me", "https://localtest.me/")
SUMMARY = "TokenCrate: this session's egress through its proxy, "


def session(run: Run) -> tuple[dict[str, str], str, str, int | None]:
    """Start `agent pi --egress report --cloud` in RPC mode, ask its proxy
    for each probe URL, and end it: the status per host (000: no answer),
    then the wrapper's stdout and stderr, and its exit status."""
    arguments = ["agent", "pi", "--egress", "report", "--cloud", "--dir", str(run.project)]
    arguments += ["--features", run.features] if run.features is not None else []
    arguments += ["--", "--mode", "rpc", "--no-session"]
    print(f"$ bash bin/tokencrate {' '.join(arguments)} (held open)", flush=True)
    before = set(run.terminals())
    stdout, stderr = run.scratch / "summary.stdout", run.scratch / "summary.stderr"
    found: dict[str, str] = {}
    with stdout.open("w", encoding="utf-8") as out, stderr.open("w", encoding="utf-8") as err:
        process = subprocess.Popen(
            ["bash", "bin/tokencrate", *arguments], cwd=ROOT, stdin=subprocess.PIPE, stdout=out, stderr=err, text=True
        )
    try:
        deadline = time.monotonic() + START_TIMEOUT
        container = ""
        while process.poll() is None and time.monotonic() < deadline and not container:
            container = next(iter(set(run.terminals()) - before), "")
            time.sleep(0 if container else 1)
        for host, url in (REACHED, REFUSED):
            if container:
                result = run.engine_run("exec", container, "bash", "-c", PROXY_STATUS, "_", url)
                found[host] = result.stdout.strip() or "000"
                print(f"    {container}: {url} -> {found[host]}", flush=True)
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=120)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        texts = [path.read_text(encoding="utf-8", errors="replace") for path in (stdout, stderr)]
        for label, text in zip(("stdout", "stderr"), texts, strict=True):
            print(f"  {label}:\n" + textwrap.indent(text, "    "), end="", flush=True)
        print(f"$ (the session ended, status {process.returncode})", flush=True)
        if run.logs:
            run.logs.mkdir(parents=True, exist_ok=True)
            for path in (stdout, stderr):
                shutil.copy2(path, run.logs / path.name)
    return found, texts[0], texts[1], process.returncode


def contract(run: Run, verdict: Verdict) -> None:
    found, stdout, stderr, status = session(run)
    verdict.expect(status == 0, f"the session exits with pi's status 0 ({status})")
    verdict.expect(found.get(REACHED[0], "")[:1] in ("2", "3"), f"{REACHED[0]} is reached ({found.get(REACHED[0])})")
    verdict.expect(found.get(REFUSED[0]) == "403", f"{REFUSED[0]} is refused ({found.get(REFUSED[0])})")
    logs = sorted(run.egress.glob("*.jsonl"))
    verdict.expect(len(logs) == 1, f"the session wrote one proxy log ({', '.join(map(str, logs)) or 'none'})")
    log = logs[0] if logs else run.egress / "missing.jsonl"
    summary = stderr.partition(SUMMARY)[2]
    verdict.expect(f"\n  log: {log}\n" in summary, f"stderr names the proxy log {log}")
    reached, _, refused = summary.partition("\n  refused ")
    verdict.expect(f"\n    {REACHED[0]}  " in reached, f"stderr names {REACHED[0]} as reached, with its bytes")
    verdict.expect(f"\n    {REFUSED[0]}  1 request" in refused, f"stderr names {REFUSED[0]} as refused once")
    verdict.expect(SUMMARY not in stdout and REFUSED[0] not in stdout, "stdout holds none of the summary")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n\n")[0])
    parser.add_argument("--features", default=None, help="the session's features (default: LLM_FEATURES)")
    parser.add_argument("--logs", default="", help="copy the session's output and proxy log here")
    run = Run(parser.parse_args())
    verdict = Verdict()
    try:
        contract(run, verdict)
    finally:
        run.cleanup()
    status, reason = verdict.result("egress summary: stderr names the reached and refused host and the log")
    print(f"\n== summary ({run.engine.name}) ==\n{status} {reason}", flush=True)
    return 1 if verdict.failed else 0


if __name__ == "__main__":
    sys.exit(main())
