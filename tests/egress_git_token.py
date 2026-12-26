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

import hashlib
import os
import secrets
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.live import Held, Live, Verdict, finish, without_model  # noqa: E402
from tokencrate import keyfiles  # noqa: E402

# A repository that does not exist: GitHub answers 401 to every request
# for it, so Git asks the helper and sends what it answers.
MISSING = "https://github.com/tokencrate-contract-test/no-such-repository-4b1d.git"
PUBLIC = "https://github.com/git/git.git"
# Each check runs in the environment of the agent's process (pi, which the
# entrypoint started with GIT_CONFIG_GLOBAL), which an `exec` does not get
# by itself.
AGENT_ENV = r"""pid=$(grep -lzs '^GIT_CONFIG_GLOBAL=' /proc/[0-9]*/environ | head -n 1 | cut -d/ -f3)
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


def write_tokens(live: Live) -> dict[str, str]:
    """A Git tokens file with a dummy token for each host."""
    tokens = {host: f"dummy-not-a-token-{secrets.token_hex(12)}" for host in ("github.com", "gitlab.com")}
    path = live.scratch / "keys" / "git-tokens.env"
    path.touch(mode=0o600)
    path.write_text(
        "".join(f"{keyfiles.git_token_name(host)}={value}\n" for host, value in tokens.items()), encoding="utf-8"
    )
    os.environ["LLM_GIT_TOKENS_FILE"] = str(path)
    return tokens


def in_agent(held: Held, script: str, *arguments: str) -> str:
    result = held.live.shell(held.container, AGENT_ENV + script, *arguments, timeout=120)
    text = (result.stdout + result.stderr).strip()
    held.live.outputs.append(text)
    print(textwrap.indent(f"{held.label}: {arguments or script.splitlines()[0]}\n{text}", "    "), flush=True)
    return text


def sources(live: Live, container: str) -> list[str]:
    return [str(mount.get("Source", "")) for mount in (live.inspect(container) or {}).get("Mounts") or []]


def with_token(live: Live, verdict: Verdict, tokens: dict[str, str]) -> None:
    held = live.hold("github", "--egress", "github", "--cloud").ready()
    copy = live.settings.build_dir / "sessions" / f"{held.id}.private" / "git-tokens"
    if verdict.expect(copy.is_file(), f"the copy {copy} exists while the session runs"):
        modes = (oct(copy.parent.stat().st_mode & 0o777), oct(copy.stat().st_mode & 0o777))
        verdict.expect(modes == ("0o700", "0o600"), f"the copy is 0600 in a 0700 directory ({modes})")
    names = in_agent(held, f"cut -d= -f1 {keyfiles.GIT_TOKENS_MOUNT_TARGET}")
    verdict.expect(names == "GIT_TOKEN_GITHUB_COM", f"the copy holds GIT_TOKEN_GITHUB_COM alone ({names})")
    count = in_agent(held, "env | grep -c '^GIT_TOKEN_' || true")
    verdict.expect(count == "0", f"env holds no GIT_TOKEN_ ({count})")
    answer = in_agent(held, FILL, "github.com")
    expected = "tokencrate " + hashlib.sha256(f"{tokens['github.com']}\n".encode()).hexdigest()
    verdict.expect(answer == expected, f"git credential fill answers github.com with its token ({answer})")
    answer = in_agent(held, FILL, "gitlab.com")
    verdict.expect(answer == "none", f"git credential fill answers gitlab.com with nothing ({answer})")
    missing = in_agent(held, LS_REMOTE, MISSING)
    verdict.expect(
        "Authentication failed" in missing
        and "could not read Username" not in missing
        and missing.endswith("status 128"),
        "git ls-remote of a missing repository sends the token, which GitHub refuses",
    )
    public = in_agent(held, LS_REMOTE, PUBLIC)
    verdict.expect(public.endswith("status 0"), "git ls-remote of a public repository answers")
    verdict.expect(str(copy) in sources(live, held.container), "the agent container mounts the copy")
    proxy = sources(live, held.proxy)
    verdict.expect(
        bool(proxy) and not any("git-tokens" in source or ".private" in source for source in proxy),
        f"the proxy container mounts neither the copy nor its directory ({len(proxy)} mounts)",
    )
    status = held.close()
    verdict.expect(status == 0, f"github: the session exits with pi's status 0 ({status})")
    verdict.expect(not copy.parent.exists(), "the copy goes with the session")


def without_token(live: Live, verdict: Verdict) -> None:
    held = live.hold("pypi", "--egress", "pypi", "--cloud").ready()
    mounted = in_agent(held, f"test -e {keyfiles.GIT_TOKENS_MOUNT_TARGET} && echo yes || echo no")
    verdict.expect(mounted == "no", f"pypi: no copy is mounted ({mounted})")
    answer = in_agent(held, FILL, "github.com")
    verdict.expect(answer == "none", f"pypi: github.com gets no credential ({answer})")
    status = held.close()
    verdict.expect(status == 0, f"pypi: the session exits with pi's status 0 ({status})")


def main() -> int:
    live = without_model("git-token", __doc__.partition("\n\n")[0])
    verdict = Verdict()
    try:
        tokens = write_tokens(live)
        with_token(live, verdict, tokens)
        without_token(live, verdict)
        leaked = [host for host, value in tokens.items() if any(value in text for text in live.outputs)]
        verdict.expect(not leaked, f"no output holds a token ({', '.join(leaked) or 'none'})")
    finally:
        live.cleanup()
    return finish(live, verdict, "git token: the helper answers the allowlisted forge alone, never the environment")


if __name__ == "__main__":
    sys.exit(main())
