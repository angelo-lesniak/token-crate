"""What the checks on a real engine share: the public CLI and the engine as
subprocesses, terminal sessions held open, and the verdict they print.

A check drives `bash bin/tokencrate ...` and reads what the engine and the
kernel report. What it expects is written in the check itself, never taken
from `tokencrate.services`, so that a wrong container cannot agree with
itself.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path

from tokencrate import agenthome, env, session
from tokencrate import engine as engines

ROOT = Path(__file__).resolve().parents[1]
# A first start builds its images.
START_TIMEOUT = 1800
READY = '"command":"get_state","success":true'

# What the container's proxy answered for "$@" (a later -x wins): the
# CONNECT answer unless the tunnel opened, else the response; 000 when
# nothing answered. NO_PROXY must not send a probe around the proxy.
PROXY_STATUS = r"""codes=$(env -u no_proxy -u NO_PROXY curl -sS -o /dev/null --max-time 20 \
  -x "$TOKENCRATE_EGRESS_PROXY" -w '%{http_connect} %{http_code}' "$@" 2>/dev/null)
connect=${codes%% *}
if [[ -n "$connect" && "$connect" != 000 && "$connect" != 200 ]]; then echo "$connect"; else echo "${codes##* }"; fi"""


class Unavailable(Exception):
    """A session a check needs did not start."""


class Verdict:
    """The findings of one check: each line is printed as it is found, and
    the check fails when one expectation did."""

    def __init__(self) -> None:
        self.failed: list[str] = []

    def expect(self, condition: bool, text: str) -> bool:
        print(f"  [{'ok' if condition else 'fail'}] {text}", flush=True)
        if not condition:
            self.failed.append(text)
        return condition

    @staticmethod
    def info(text: str) -> None:
        print(f"  [info] {text}", flush=True)

    def result(self, passed: str) -> tuple[str, str]:
        if not self.failed:
            return "PASS", passed
        more = f" (+{len(self.failed) - 2} more)" if len(self.failed) > 2 else ""
        return "FAIL", "; ".join(self.failed[:2]) + more


def served(code: str) -> bool:
    return code[:1] in ("2", "3")


def name_of(document: dict) -> str:
    return document["Name"].lstrip("/")


def role_of(document: dict) -> str:
    return document["Config"]["Labels"].get("io.tokencrate.role", "")


class Live:
    """One run of a check: the settings, the engine, and a scratch directory
    with the projects whose agent homes and proxy logs `cleanup` removes.
    `settings` win over .env for every command of the run."""

    def __init__(self, label: str, features: str | None = None, **settings: str) -> None:
        # `timeout` and a cancelled job end a check as Ctrl-C does: with its cleanup.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        os.environ.pop("HF_TOKEN", None)
        os.environ.update(settings)
        self.settings = env.load(ROOT)
        self.engine = engines.detect(self.settings)
        self.project_name = self.settings.project_name
        self.features = features
        self.agents_dir = ROOT / self.settings.agents_dir
        self.scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix=f"tokencrate-{label}-")))
        roots = [entry for entry in self.settings.get("LLM_PROJECT_ROOTS").split(":") if entry]
        os.environ["LLM_PROJECT_ROOTS"] = ":".join([*roots, str(self.scratch)])
        self.projects: list[Path] = []
        self.sessions: list[Held] = []
        # Everything the commands and sessions printed, for the searches for keys.
        self.outputs: list[str] = []
        print(f"engine {self.engine.name}, project {self.project_name}, scratch {self.scratch}", flush=True)

    # --- Commands -------------------------------------------------------

    def tokencrate(
        self, *arguments: str, extra: dict[str, str] | None = None, timeout: float = START_TIMEOUT
    ) -> subprocess.CompletedProcess:
        """The shim with a closed stdin; its output is echoed and kept."""
        result = subprocess.run(
            ["bash", "bin/tokencrate", *arguments],
            cwd=ROOT,
            env={**os.environ, **(extra or {})},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            check=False,
        )
        self.echo(f"$ bash bin/tokencrate {' '.join(arguments)}", result.stdout)
        return result

    def echo(self, title: str, text: str) -> None:
        self.outputs.append(text)
        print(f"{title}\n{textwrap.indent(text, '    ')}", end="" if text.endswith("\n") else "\n", flush=True)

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

    def shell(self, container: str, script: str, *arguments: str, timeout: float = 60, sh: str = "bash"):
        return self.engine_run("exec", container, sh, "-c", script, "_", *arguments, timeout=timeout)

    def through_proxy(self, container: str, url: str, *curl: str) -> str:
        return self.shell(container, PROXY_STATUS, *curl, url).stdout.strip() or "000"

    def options(self) -> list[str]:
        return ["--features", self.features] if self.features is not None else []

    # --- What the engine has --------------------------------------------

    def listed(self, kind: str, **labels: str) -> list[str]:
        """The IDs (volumes: names) of this project's containers, volumes, or
        networks, with these further labels (`role`, `session`)."""
        flags = ["--all"] if kind == "container" else []
        wanted = {"project": self.project_name, **labels}
        filters = [word for key, value in wanted.items() for word in ("--filter", f"label=io.tokencrate.{key}={value}")]
        result = self.engine_run(kind, "ls", "--quiet", *flags, *filters)
        if result.returncode:
            raise RuntimeError(f"{kind} ls failed: {result.stderr.strip()}")
        return result.stdout.split()

    def inspect_all(self, kind: str, names: list[str]) -> list[dict]:
        """The documents of those that exist."""
        result = self.engine_run(kind, "inspect", *names) if names else None
        return json.loads(result.stdout or "[]") if result else []

    def inspect(self, name: str, kind: str = "container") -> dict | None:
        return next(iter(self.inspect_all(kind, [name])), None)

    def sources(self, container: str) -> list[str]:
        """The host paths and volumes a container mounts."""
        return [str(mount.get("Source", "")) for mount in (self.inspect(container) or {}).get("Mounts") or []]

    def containers(self, **labels: str) -> list[dict]:
        return self.inspect_all("container", self.listed("container", **labels))

    # --- Projects and sessions ------------------------------------------

    def project(self, name: str) -> Path:
        path = self.scratch / "projects" / name
        if path not in self.projects:
            path.mkdir(parents=True)
            (path / "README.md").write_text("# Scratch project\n", encoding="utf-8")
            self.projects.append(path)
        return path

    def egress_logs(self, project: Path) -> Path:
        return self.agents_dir / "egress" / agenthome.agent_home_name(project)

    def agent_homes(self, project: Path) -> list[Path]:
        return [session.agent_home_directory(self.settings, agent, project) for agent in agenthome.AGENTS]

    def hold(self, label: str, *options: str, project: str = "", extra: dict[str, str] | None = None) -> Held:
        return Held(self, label, self.project(project or label), options, extra or {})

    def stop_uis(self, *names: str) -> None:
        """Stop those that run or whose start was cut off: a volume is the
        first thing a start makes."""
        for name in names:
            if self.listed("volume", ui=name):
                self.tokencrate("ui", "stop", name)

    def cleanup(self) -> None:
        for held in list(self.sessions):
            held.close()
        for project in self.projects:
            for directory in (self.egress_logs(project), *self.agent_homes(project)):
                shutil.rmtree(directory, ignore_errors=True)
        shutil.rmtree(self.scratch, ignore_errors=True)


class Held:
    """A terminal session that lives until `close`: `agent pi` in RPC mode
    waits for commands on its stdin and calls no model by itself. Its
    process group is its own, for `interrupt`. Several may start side by
    side; `ready` waits for one."""

    def __init__(self, live: Live, label: str, project: Path, options: tuple[str, ...], extra: dict[str, str]) -> None:
        self.live, self.label = live, label
        self.command = ["agent", "pi", *options, "--dir", str(project), *live.options()]
        self.command += ["--", "--mode", "rpc", "--no-session"]
        self.stdout, self.stderr = (live.scratch / f"{label}.{stream}" for stream in ("stdout", "stderr"))
        self.container = ""
        with self.stdout.open("w") as out, self.stderr.open("w") as err:
            self.process = subprocess.Popen(
                ["bash", "bin/tokencrate", *self.command],
                cwd=ROOT,
                env={**os.environ, **extra},
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
                text=True,
                start_new_session=True,
            )
        live.sessions.append(self)
        self.process.stdin.write('{"type":"get_state","id":"ready"}\n')
        self.process.stdin.flush()

    @property
    def id(self) -> str:
        """What the names of the session's volumes, proxy, and publisher hold."""
        return self.container.removeprefix("tokencrate-")

    @property
    def proxy(self) -> str:
        return f"tokencrate-proxy-{self.id}"

    def ready(self) -> Held:
        """Return once pi answers, so that the entrypoint has finished."""
        deadline = time.monotonic() + START_TIMEOUT
        while READY not in self.stdout.read_text(encoding="utf-8", errors="replace"):
            if self.process.poll() is not None or time.monotonic() > deadline:
                self.close()
                raise Unavailable(f"the session {self.label} did not start (status {self.process.returncode})")
            time.sleep(0.1)
        # The shim is replaced by the package, which keeps its PID.
        mark = f"{self.process.pid}:"
        found = [
            item
            for item in self.live.containers(role="agent")
            if item["Config"]["Labels"]["io.tokencrate.wrapper"].startswith(mark)
        ]
        if len(found) != 1:
            raise Unavailable(f"the session {self.label} has {len(found)} agent containers")
        self.container = name_of(found[0])
        return self

    def interrupt(self) -> None:
        """What Ctrl-C sends: SIGINT to the whole process group."""
        os.killpg(self.process.pid, signal.SIGINT)

    def close(self) -> int:
        """End pi by closing its stdin; the wrapper's status."""
        if self not in self.live.sessions:
            return self.process.returncode
        self.live.sessions.remove(self)
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            print(f"  [info] the session {self.label} did not end; killing it", flush=True)
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()
            if self.container:
                self.live.engine_run("rm", "--force", self.container)
        for path in (self.stdout, self.stderr):
            self.live.echo(
                f"$ bash bin/tokencrate {' '.join(self.command)} ({path.suffix[1:]}, status {self.process.returncode})",
                path.read_text(encoding="utf-8", errors="replace"),
            )
        return self.process.returncode


def without_model(label: str, description: str) -> Live:
    """The run of a check whose sessions use no model server: they start
    with `--cloud` on a keys file with a dummy key, which nothing sends."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--features", default=None, help="the sessions' features (default: LLM_FEATURES)")
    arguments = parser.parse_args()
    # What an .env may switch on that needs the model server.
    without = dict.fromkeys(("LLM_MODEL_SERVER", *env.MODEL_CLIENT_KEYS), "false")
    live = Live(label, arguments.features, **without)
    keys = live.scratch / "keys" / "cloud-keys.env"
    keys.parent.mkdir(mode=0o700)
    keys.touch(mode=0o600)
    keys.write_text("ANTHROPIC_API_KEY=sk-dummy-not-a-key\n", encoding="utf-8")
    os.environ["LLM_CLOUD_KEYS_FILE"] = str(keys)
    return live


def finish(live: Live, verdict: Verdict, passed: str) -> int:
    status, reason = verdict.result(passed)
    print(f"\n== summary ({live.engine.name}) ==\n{status} {reason}", flush=True)
    return 1 if verdict.failed else 0
