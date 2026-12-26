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

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.live import Live, Verdict, finish, served, without_model  # noqa: E402

REACHED = "example.com"
# A public name of 127.0.0.1, which every session's proxy refuses.
REFUSED = "localtest.me"
SUMMARY = "TokenCrate: this session's egress through its proxy, "


def contract(live: Live, verdict: Verdict) -> None:
    held = live.hold("summary", "--egress", "report", "--cloud").ready()
    codes = {host: live.through_proxy(held.container, f"https://{host}/") for host in (REACHED, REFUSED)}
    status = held.close()
    stdout, stderr = (path.read_text(encoding="utf-8", errors="replace") for path in (held.stdout, held.stderr))
    verdict.expect(status == 0, f"the session exits with pi's status 0 ({status})")
    verdict.expect(served(codes[REACHED]), f"{REACHED} is reached ({codes[REACHED]})")
    verdict.expect(codes[REFUSED] == "403", f"{REFUSED} is refused ({codes[REFUSED]})")
    logs = sorted(live.egress_logs(live.project("summary")).glob("*.jsonl"))
    verdict.expect(len(logs) == 1, f"the session wrote one proxy log ({', '.join(map(str, logs)) or 'none'})")
    summary = stderr.partition(SUMMARY)[2]
    verdict.expect(bool(logs) and f"\n  log: {logs[0]}\n" in summary, "stderr names the proxy log")
    reached, _, refused = summary.partition("\n  refused ")
    verdict.expect(f"\n    {REACHED}  " in reached, f"stderr names {REACHED} as reached, with its bytes")
    verdict.expect(f"\n    {REFUSED}  1 request" in refused, f"stderr names {REFUSED} as refused once")
    verdict.expect(bool(stdout) and SUMMARY not in stdout and REFUSED not in stdout, "stdout holds none of the summary")


def main() -> int:
    live = without_model("summary", __doc__.partition("\n\n")[0])
    verdict = Verdict()
    try:
        contract(live, verdict)
    finally:
        live.cleanup()
    return finish(live, verdict, "egress summary: stderr names the reached and refused host and the log")


if __name__ == "__main__":
    sys.exit(main())
