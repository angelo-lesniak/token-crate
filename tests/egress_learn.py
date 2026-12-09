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

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.egress_filter import PROXY_STATUS, TERMINAL_RE, Verdict, container_env  # noqa: E402
from tokencrate import agenthome, env, session  # noqa: E402
from tokencrate import engine as engines  # noqa: E402

# Reached in report mode: a CONNECT tunnel and a plain request.
REACHED = {"example.com": "https://example.com/", "example.org": "http://example.org/"}
# A public name of 127.0.0.1, which every session's proxy refuses.
REFUSED = ("localtest.me", "https://localtest.me/")
# Never asked for in report mode, so the learned list refuses it.
UNASKED = ("example.net", "https://example.net/")
START_TIMEOUT = 1800


class Run:
    def __init__(self, arguments: argparse.Namespace) -> None:
        os.environ.pop("HF_TOKEN", None)
        self.scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="tokencrate-learn-")))
        keys = self.scratch / "keys" / "cloud-keys.env"
        keys.parent.mkdir(mode=0o700)
        keys.write_text(f"ANTHROPIC_API_KEY=sk-dummy-not-a-key-{secrets.token_hex(12)}\n", encoding="utf-8")
        keys.chmod(0o600)
        # The environment wins over .env for every wrapper command.
        os.environ.update(LLM_MODEL_SERVER="false", LLM_CLOUD_KEYS_FILE=str(keys))
        self.settings = env.load(ROOT)
        roots = [entry for entry in self.settings.get("LLM_PROJECT_ROOTS").split(":") if entry]
        os.environ["LLM_PROJECT_ROOTS"] = ":".join([*roots, str(self.scratch)])
        self.engine = engines.detect(self.settings, launching=False)
        self.features: str | None = arguments.features
        self.logs = Path(arguments.logs) / self.engine.name if arguments.logs else None
        self.agents_dir = ROOT / self.settings.agents_dir
        self.project = self.scratch / "projects" / "learn"
        self.project.mkdir(parents=True)
        self.name = f"tc-learn-{secrets.token_hex(4)}"
        self.list = ROOT / "local" / "allowlists" / f"{self.name}.toml"
        self.egress = self.agents_dir / "egress" / agenthome.agent_home_name(self.project)
        print(f"engine {self.engine.name}, scratch {self.scratch}, list {self.name}", flush=True)

    def tokencrate(self, *arguments: str) -> subprocess.CompletedProcess:
        print(f"$ bash bin/tokencrate {' '.join(arguments)}", flush=True)
        result = subprocess.run(
            ["bash", "bin/tokencrate", *arguments],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=600,
            check=False,
        )
        print(textwrap.indent(result.stdout, "    "), end="", flush=True)
        return result

    def engine_run(self, *arguments: str, timeout: float = 60) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.engine.name, *arguments],
            env=self.engine.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def terminals(self) -> dict[str, dict]:
        """The running terminal sessions with a route out, by name."""
        ids = self.engine_run("ps", "-q").stdout.split()
        documents = self.engine_run("container", "inspect", *ids).stdout if ids else "[]"
        return {
            document["Name"].lstrip("/"): document
            for document in json.loads(documents or "[]")
            if TERMINAL_RE.fullmatch(document["Name"].lstrip("/"))
            and "TOKENCRATE_EGRESS_PROXY" in container_env(document)
        }

    def session(self, egress: str, label: str, probes: dict[str, str]) -> dict[str, str]:
        """Start `agent pi --egress <egress> --cloud` in RPC mode, ask its
        proxy for each probe URL, and end it; the status per host (000:
        no answer, '' when the session did not start)."""
        arguments = ["agent", "pi", "--egress", egress, "--cloud", "--dir", str(self.project)]
        arguments += ["--features", self.features] if self.features is not None else []
        arguments += ["--", "--mode", "rpc", "--no-session"]
        print(f"$ bash bin/tokencrate {' '.join(arguments)} (held open)", flush=True)
        before = set(self.terminals())
        output = self.scratch / f"{label}.log"
        found: dict[str, str] = {}
        with output.open("w", encoding="utf-8") as sink:
            process = subprocess.Popen(
                ["bash", "bin/tokencrate", *arguments],
                cwd=ROOT,
                stdin=subprocess.PIPE,
                stdout=sink,
                stderr=subprocess.STDOUT,
                text=True,
            )
        try:
            deadline = time.monotonic() + START_TIMEOUT
            container = ""
            while process.poll() is None and time.monotonic() < deadline and not container:
                container = next(iter(set(self.terminals()) - before), "")
                time.sleep(0 if container else 1)
            for host, url in probes.items():
                if container:
                    result = self.engine_run("exec", container, "bash", "-c", PROXY_STATUS, "_", url)
                    found[host] = result.stdout.strip() or "000"
                    print(f"    {container}: {url} -> {found[host]}", flush=True)
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=120)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            text = output.read_text(encoding="utf-8", errors="replace")
            print(textwrap.indent(text, "    ") + f"$ (the session ended, status {process.returncode})", flush=True)
            if self.logs:
                self.logs.mkdir(parents=True, exist_ok=True)
                shutil.copy2(output, self.logs / output.name)
        return found

    def cleanup(self) -> None:
        if self.logs:
            for log in sorted(self.egress.glob("*.jsonl")):
                shutil.copy2(log, self.logs / log.name)
            if self.list.is_file():
                shutil.copy2(self.list, self.logs / self.list.name)
        self.list.unlink(missing_ok=True)
        shutil.rmtree(self.egress, ignore_errors=True)
        for agent in agenthome.AGENTS:
            shutil.rmtree(session.agent_home_directory(self.settings, agent, self.project), ignore_errors=True)
        shutil.rmtree(self.scratch, ignore_errors=True)


def contract(run: Run, verdict: Verdict) -> None:
    probes = {**REACHED, REFUSED[0]: REFUSED[1]}
    report = run.session("report", "report", probes)
    for host in REACHED:
        verdict.expect(report.get(host, "")[:1] in ("2", "3"), f"report: {host} is reached ({report.get(host)})")
    verdict.expect(report.get(REFUSED[0]) == "403", f"report: {REFUSED[0]} is refused ({report.get(REFUSED[0])})")
    learned = run.tokencrate("allowlists", "learn", run.name, "--dir", str(run.project))
    verdict.expect(learned.returncode == 0, f"allowlists learn {run.name} exits 0 ({learned.returncode})")
    verdict.expect("class full" in learned.stdout and "Review it" in learned.stdout, "learn prints class and review")
    if not run.list.is_file():
        verdict.expect(False, f"{run.list} exists")
        return
    text = run.list.read_text(encoding="utf-8")
    document = tomllib.loads(text)
    hosts = document.get("hosts", [])
    verdict.expect(set(REACHED) <= set(hosts), f"the list holds {', '.join(REACHED)} ({', '.join(hosts)})")
    verdict.expect(REFUSED[0] not in hosts, f"the list does not hold {REFUSED[0]}")
    verdict.expect(f"#   {REFUSED[0]}" in text, f"a comment names {REFUSED[0]} as refused")
    verdict.expect(document.get("class") == "full", f"the class is full ({document.get('class')})")
    verdict.expect((run.list.stat().st_mode & 0o777) == 0o600, "the list is mode 0600")
    filtered = run.session(run.name, "filtered", {**probes, UNASKED[0]: UNASKED[1]})
    for host in REACHED:
        verdict.expect(
            filtered.get(host, "")[:1] in ("2", "3"), f"{run.name}: {host} is reached ({filtered.get(host)})"
        )
    for host, _ in (REFUSED, UNASKED):
        verdict.expect(filtered.get(host) == "403", f"{run.name}: {host} is refused ({filtered.get(host)})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n\n")[0])
    parser.add_argument("--features", default=None, help="the sessions' features (default: LLM_FEATURES)")
    parser.add_argument("--logs", default="", help="copy the session outputs, proxy logs, and list here")
    run = Run(parser.parse_args())
    verdict = Verdict()
    try:
        contract(run, verdict)
    finally:
        run.cleanup()
    status, reason = verdict.result("learn mode: report reached two hosts, the learned list the same two only")
    print(f"\n== summary ({run.engine.name}) ==\n{status} {reason}", flush=True)
    return 1 if verdict.failed else 0


if __name__ == "__main__":
    sys.exit(main())
