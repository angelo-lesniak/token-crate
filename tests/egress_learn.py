#!/usr/bin/env python3
"""Contract test of learn mode (`allowlists learn`) on the engine
bin/tokencrate selects, with no model server.

A terminal session in report mode (`agent pi --egress report --cloud`, on a
dummy keys file, held open by pi's RPC mode) reaches two hosts, one over a
CONNECT tunnel and one with a plain request, and is refused a public name
of a loopback address. `allowlists learn` writes a list from its proxy log:
both hosts and not the refused one. A second session started with that
list reaches both hosts and is refused the third and a host it never
asked for. It needs the network, LLM_MODEL_SERVER is set to false for
its commands, and it removes the list, the scratch project, its agent
home, and its proxy logs after copying them to `--logs`.

Run it on each engine (Docker Engine with CONTAINER_ENGINE=docker
DOCKER_CONTEXT=default):

    python3 tests/egress_learn.py [--features names] [--logs directory]

The status is 1 when an expectation failed. The module name keeps it out
of the `test_*` discovery of the static gate.
"""

from __future__ import annotations

import secrets
import shutil
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.live import Live, Verdict, finish, served, without_model  # noqa: E402

# Reached in report mode: a CONNECT tunnel and a plain request.
REACHED = {"example.com": "https://example.com/", "example.org": "http://example.org/"}
# A public name of 127.0.0.1, which every session's proxy refuses.
REFUSED = {"localtest.me": "https://localtest.me/"}
# Never asked for in report mode, so the learned list refuses it.
UNASKED = {"example.net": "https://example.net/"}


def answers(live: Live, egress: str, label: str, probes: dict[str, str]) -> dict[str, str]:
    """What the proxy of a session with this egress answers for each host."""
    held = live.hold(label, "--egress", egress, "--cloud", project="learn").ready()
    found = {host: held.through_proxy(url) for host, url in probes.items()}
    held.close()
    return found


def contract(live: Live, verdict: Verdict, name: str, path: Path) -> None:
    report = answers(live, "report", "report", REACHED | REFUSED)
    for host in REACHED:
        verdict.expect(served(report[host]), f"report: {host} is reached ({report[host]})")
    for host in REFUSED:
        verdict.expect(report[host] == "403", f"report: {host} is refused ({report[host]})")
    learned = live.tokencrate("allowlists", "learn", name, "--dir", str(live.project("learn")))
    verdict.expect(learned.returncode == 0, f"allowlists learn {name} exits 0 ({learned.returncode})")
    verdict.expect("class full" in learned.stdout and "Review it" in learned.stdout, "learn prints class and review")
    if not verdict.expect(path.is_file(), f"{path} exists"):
        return
    text = path.read_text(encoding="utf-8")
    document = tomllib.loads(text)
    hosts = document.get("hosts", [])
    verdict.expect(sorted(hosts) == sorted(REACHED), f"the list holds the hosts reached alone ({', '.join(hosts)})")
    for host in REFUSED:
        verdict.expect(f"#   {host}" in text, f"a comment names {host} as refused")
    verdict.expect(document.get("class") == "full", f"the class is full ({document.get('class')})")
    verdict.expect((path.stat().st_mode & 0o777) == 0o600, "the list is mode 0600")
    filtered = answers(live, name, "filtered", REACHED | REFUSED | UNASKED)
    for host in REACHED:
        verdict.expect(served(filtered[host]), f"{name}: {host} is reached ({filtered[host]})")
    for host in REFUSED | UNASKED:
        verdict.expect(filtered[host] == "403", f"{name}: {host} is refused ({filtered[host]})")


def main() -> int:
    live = without_model("learn", __doc__.partition("\n\n")[0])
    verdict = Verdict()
    name = f"tc-learn-{secrets.token_hex(4)}"
    path = ROOT / "local" / "allowlists" / f"{name}.toml"
    try:
        contract(live, verdict, name, path)
        if live.logs and path.is_file():
            shutil.copy2(path, live.logs / path.name)
    finally:
        path.unlink(missing_ok=True)
        live.cleanup()
    return finish(live, verdict, "learn mode: report reached two hosts, the learned list the same two only")


if __name__ == "__main__":
    sys.exit(main())
