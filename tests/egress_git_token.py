#!/usr/bin/env python3
"""Contract test of Git over HTTPS with a session's token on the engine
bin/tokencrate selects, with no model server.

A terminal session started with `--egress github` (`agent pi --cloud`, on
a dummy keys file, held open by pi's RPC mode) and a Git tokens file of
two dummy tokens, for github.com and gitlab.com, gets a copy of the
github.com line alone, mounted into its agent container and not its
proxy. In the environment of its agent process, `git credential fill`
answers github.com with the token and gitlab.com with nothing, `env`
holds no GIT_TOKEN_, and `git ls-remote` of a repository that does not exist sends the token, which
GitHub refuses (`Authentication failed`), while a public repository
answers. A second session with `--egress pypi` gets no copy. The copy
goes with each session. It needs the network, LLM_MODEL_SERVER is set to
false for its commands, it prints no token (only the SHA-256 of the
answer), and it removes the scratch project, its agent home, and its
proxy logs after copying the session outputs to `--logs`.

Run it on each engine (Docker Engine with CONTAINER_ENGINE=docker
DOCKER_CONTEXT=default):

    python3 tests/egress_git_token.py [--features names] [--logs directory]

The status is 1 when an expectation failed. The module name keeps it out
of the `test_*` discovery of the static gate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.egress_filter import Verdict  # noqa: E402
from tests.egress_learn import START_TIMEOUT, Run  # noqa: E402
from tokencrate import keyfiles, session  # noqa: E402

# A repository that does not exist: GitHub answers 401 to every request
# for it, so Git asks the helper and sends what it answers.
MISSING = "https://github.com/tokencrate-contract-test/no-such-repository-4b1d.git"
PUBLIC = "https://github.com/git/git.git"
# Each check runs in the environment of the agent's process (pi, which
# the entrypoint started with GIT_CONFIG_GLOBAL), which an `exec` does not
# get by itself; the container can be listed before its entrypoint has
# started pi, so the first check waits for it.
AGENT_ENV = r"""for _ in $(seq 60); do
  pid=$(for p in /proc/[0-9]*; do grep -qz '^GIT_CONFIG_GLOBAL=' "$p/environ" 2>/dev/null \
    && { echo "${p#/proc/}"; break; }; done)
  [[ -z "$pid" ]] || break
  sleep 1
done
[[ -n "$pid" ]] || { echo "no agent process"; exit 1; }
while IFS= read -r -d '' pair; do export "$pair"; done < "/proc/$pid/environ"
"""
# The credential helper's answer for a host: its user name and the
# SHA-256 of its password, or `none`.
FILL = r"""answer=$(printf 'protocol=https\nhost=%s\n\n' "$1" | GIT_TERMINAL_PROMPT=0 git credential fill 2>/dev/null) \
  || { echo none; exit 0; }
printf '%s %s\n' "$(sed -n 's/^username=//p' <<< "$answer")" \
  "$(sed -n 's/^password=//p' <<< "$answer" | sha256sum | cut -c1-64)" """
LS_REMOTE = r"""GIT_TERMINAL_PROMPT=0 git ls-remote "$1" HEAD 2>&1 | tail -n 3; echo "status ${PIPESTATUS[0]}" """


class TokenRun(Run):
    def __init__(self, arguments: argparse.Namespace) -> None:
        super().__init__(arguments)
        self.tokens = {"github.com": f"dummy-not-a-token-{secrets.token_hex(12)}"}
        self.tokens["gitlab.com"] = f"dummy-not-a-token-{secrets.token_hex(12)}"
        path = self.scratch / "keys" / "git-tokens.env"
        path.write_text(
            "".join(f"{keyfiles.git_token_name(host)}={value}\n" for host, value in self.tokens.items()),
            encoding="utf-8",
        )
        path.chmod(0o600)
        os.environ["LLM_GIT_TOKENS_FILE"] = str(path)
        self.outputs: list[str] = []

    def held(self, egress: str, label: str, check: Callable[[str], None]) -> int | None:
        """Start `agent pi --egress <egress> --cloud` in RPC mode, run
        `check` with its container's name, and end it; its exit status."""
        arguments = ["agent", "pi", "--egress", egress, "--cloud", "--dir", str(self.project)]
        arguments += ["--features", self.features] if self.features is not None else []
        arguments += ["--", "--mode", "rpc", "--no-session"]
        print(f"$ bash bin/tokencrate {' '.join(arguments)} (held open)", flush=True)
        before = set(self.terminals())
        output = self.scratch / f"{label}.log"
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
            if container:
                check(container)
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=120)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            text = output.read_text(encoding="utf-8", errors="replace")
            self.outputs.append(text)
            print(textwrap.indent(text, "    ") + f"$ (the session ended, status {process.returncode})", flush=True)
            if self.logs:
                self.logs.mkdir(parents=True, exist_ok=True)
                shutil.copy2(output, self.logs / output.name)
        return process.returncode

    def shell(self, container: str, script: str, *arguments: str) -> str:
        result = self.engine_run("exec", container, "bash", "-c", AGENT_ENV + script, "_", *arguments, timeout=120)
        text = (result.stdout + result.stderr).strip()
        self.outputs.append(text)
        print(textwrap.indent(f"{container}: {arguments or script.splitlines()[0]}\n{text}", "    "), flush=True)
        return text

    def mounts(self, container: str) -> list[str]:
        document = self.engine_run("container", "inspect", container).stdout
        found = json.loads(document or "[]")
        return [str(mount.get("Source", "")) for item in found for mount in item.get("Mounts") or []]


def digest(value: str) -> str:
    return hashlib.sha256(f"{value}\n".encode()).hexdigest()


def contract(run: TokenRun, verdict: Verdict) -> None:
    seen: dict[str, str] = {}

    def with_token(container: str) -> None:
        names = session.session_names(run.settings.build_dir, container)
        private = keyfiles.private_directory(ROOT / names.directory)
        copy = private / "git-tokens"
        verdict.expect(copy.is_file(), f"the copy {copy} exists while the session runs")
        if copy.is_file():
            modes = (oct(private.stat().st_mode & 0o777), oct(copy.stat().st_mode & 0o777))
            verdict.expect(modes == ("0o700", "0o600"), f"the copy is 0600 in a 0700 directory ({modes})")
        seen["private"] = str(private)
        seen["names"] = run.shell(container, f"cut -d= -f1 {keyfiles.GIT_TOKENS_MOUNT_TARGET}")
        seen["env"] = run.shell(container, "env | grep -c '^GIT_TOKEN_' || true")
        for host in run.tokens:
            seen[host] = run.shell(container, FILL, host)
        seen["missing"] = run.shell(container, LS_REMOTE, MISSING)
        seen["public"] = run.shell(container, LS_REMOTE, PUBLIC)
        agent_mounts = run.mounts(container)
        proxy_mounts = run.mounts(names.container)
        seen["agent mounts"] = " ".join(agent_mounts)
        seen["proxy mounts"] = " ".join(proxy_mounts)

    status = run.held("github", "github", with_token)
    verdict.expect(status == 0, f"github: the session exits with pi's status 0 ({status})")
    verdict.expect(
        seen.get("names") == "GIT_TOKEN_GITHUB_COM", f"the copy holds GIT_TOKEN_GITHUB_COM alone ({seen.get('names')})"
    )
    verdict.expect(seen.get("env") == "0", f"env holds no GIT_TOKEN_ ({seen.get('env')})")
    expected = f"tokencrate {digest(run.tokens['github.com'])}"
    verdict.expect(
        seen.get("github.com") == expected,
        f"git credential fill answers github.com with its token ({seen.get('github.com')})",
    )
    verdict.expect(
        seen.get("gitlab.com") == "none",
        f"git credential fill answers gitlab.com with nothing ({seen.get('gitlab.com')})",
    )
    missing = seen.get("missing", "")
    verdict.expect(
        "Authentication failed" in missing
        and "could not read Username" not in missing
        and missing.endswith("status 128"),
        "git ls-remote of a missing repository sends the token, which GitHub refuses",
    )
    verdict.expect(seen.get("public", "").endswith("status 0"), "git ls-remote of a public repository answers")
    verdict.expect(seen.get("private", "-") in seen.get("agent mounts", ""), "the agent container mounts the copy")
    verdict.expect(
        "git-tokens" not in seen.get("proxy mounts", "-") and ".private" not in seen.get("proxy mounts", "-"),
        "the proxy container mounts neither the copy nor its directory",
    )
    verdict.expect(not Path(seen.get("private", "/nonexistent")).exists(), "the copy goes with the session")

    other: dict[str, str] = {}

    def without_token(container: str) -> None:
        other["mounted"] = run.shell(container, f"test -e {keyfiles.GIT_TOKENS_MOUNT_TARGET} && echo yes || echo no")
        other["github.com"] = run.shell(container, FILL, "github.com")

    status = run.held("pypi", "pypi", without_token)
    verdict.expect(status == 0, f"pypi: the session exits with pi's status 0 ({status})")
    verdict.expect(other.get("mounted") == "no", f"pypi: no copy is mounted ({other.get('mounted')})")
    verdict.expect(
        other.get("github.com") == "none", f"pypi: github.com gets no credential ({other.get('github.com')})"
    )
    leaked = [host for host, value in run.tokens.items() if any(value in text for text in run.outputs)]
    verdict.expect(not leaked, f"no output holds a token ({', '.join(leaked) or 'none'})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n\n")[0])
    parser.add_argument("--features", default=None, help="the sessions' features (default: LLM_FEATURES)")
    parser.add_argument("--logs", default="", help="copy the session outputs and proxy logs here")
    run = TokenRun(parser.parse_args())
    verdict = Verdict()
    try:
        contract(run, verdict)
    finally:
        run.cleanup()
    status, reason = verdict.result("git token: the helper answers the allowlisted forge alone, never the environment")
    print(f"\n== summary ({run.engine.name}) ==\n{status} {reason}", flush=True)
    return 1 if verdict.failed else 0


if __name__ == "__main__":
    sys.exit(main())
