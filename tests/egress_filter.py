#!/usr/bin/env python3
"""Runtime proof of filtered egress (`--egress <allowlist>`) on the engine
bin/tokencrate selects, from inside each placement of the session proxy.

It drives the public CLI (`bash bin/tokencrate ...`) and reads what the
engine reports (`container inspect`, `network inspect`, `logs`, and `exec`
probes in the session and proxy containers); beyond the starts it changes
one thing, killing one proxy (T15k). Three sessions are long-lived: pi-web
filtered by a test allowlist and the npm and github lists (with dotnet
when that feature is selected), a copy of pi-web under local/uis in report
mode, and a terminal session (`agent pi --egress`, the same lists) held
open by pi's RPC mode on a stdin the script closes at the end. It stops
what it started and removes the allowlist files, the UI copy, the scratch
projects, and their agent homes.

Run it after `up`, with no pi-web UI running, on each engine (Docker
Engine with CONTAINER_ENGINE=docker DOCKER_CONTEXT=default):

    python3 tests/egress_filter.py [--only ids] [--features names] [--profile id] [--dns-log] [--cloud-dummy]

The checks, with the placements they run in (UI: the filtered and the
report browser UI; terminal: the filtered terminal session; check: the
containment check `smoke --agent` in its own session):

    P1    check, filtered and report: 0 failures, no other session
          reachable, the relay serves the model, an address is refused
    P3    check, offline: the relay serves the model and forwards
          nothing, no name resolves
    T1    UI, terminal: no default route and no route through a gateway;
          a client that ignores the proxy gets no connection
    T2    UI, terminal: no public name resolves, by getent or Node's resolver
    T3    filtered UI, report UI: a listed host answers, an unlisted or
          denied host gets 403, report mode allows, each request is logged
          to a private JSON-lines file that tokencrate.egresslog reads
          whole, with the bytes to a listed host (logs this run wrote
          to); filtered UI, terminal: a
          refusal carries the denial page and its X-Squid-Error header
    T4    UI, terminal: IPv4, IPv6, hex, decimal, loopback, and metadata
          literals get 403
    T5    UI, terminal: public names of private addresses, the host's
          names, the model by name, and the session networks' gateways
          are refused
    T6    filtered UI: a denied, an unlisted, and a literal name cause no
          DNS query; an allowed one is looked up and, since it does not
          exist, refused (--dns-log; MANUAL without it)
    T7    filtered UI: a listed name whose AAAA record is a NAT64 address
          (64:ff9b::/96, as DNS64 answers an IPv4-only host) is served
          when the IPv4 address inside is public, refused when it is
          10.0.0.1 (--dns-log; MANUAL without it)
    T8    UI, terminal: ports 22, 25, and 8080 get 403; CONNECT to port 80
          of a listed host is served
    T9    filtered UI: the agent has no capability and cannot switch
          forwarding on; the proxy has no capability and ip_forward=0; the
          session and agents networks are internal and do not forward
    T10   filtered UI, terminal: UDP to public resolvers and HTTP/3 get
          no answer
    T12   UI, check: neither UI reaches the other's proxy; an offline
          check reaches no other session's agent or proxy
    T13   filtered UI, terminal: Node fetch, npm, git over HTTPS, and
          dotnet (with the dotnet feature) pass the proxy; Node without
          NODE_USE_ENV_PROXY fails closed; in both UIs, curl and Node
          reach llama directly through NO_PROXY; pi web search stays
          MANUAL
    T15k  filtered UI: with its proxy killed nothing connects, no route
          and no name appear; `ui stop` removes the proxy and the network
    T15r  no container: a bare, empty, missing, or invalid allowlist,
          the retired --egress all and --cloud all, the retired
          --no-peers, and an offline terminal start without the model
          server are refused
    T16   filtered UI with --cloud anthropic and a keys file of two
          providers: its copy and every process environment hold the
          Anthropic key alone; a planted key is in no proxy log, container
          log or document, or wrapper output; another provider gets 403
    CLOUD terminal (`agent pi --cloud <provider>`): one real prompt is
          answered through the provider's allowlist and logged, and no
          key value appears in output, log, or agent home

Each check prints PASS, FAIL, SKIP, or MANUAL with its reason, and a table
follows at the end; the status is 1 when a check failed. CLOUD runs when
LLM_CLOUD_KEYS_FILE exists (EGRESS_CLOUD_PROVIDER, default anthropic,
names the allowlist and pi's provider; EGRESS_CLOUD_MODEL the model); the
file is read only to search outputs for its values and never printed.
With `--cloud-dummy` CLOUD writes its own keys file with an invalid key
for the provider and another provider's instead, and expects the
provider's 401 through the tunnel. `--dns-log`
runs CoreDNS (DNS_LOG_IMAGE) on the stack's default network, appends it as
`dns_nameservers` to the filtered UI's session.conf, reconfigures the
proxy for T6 and T7, and restores and removes both after. The module
name keeps it out of the `test_*` discovery of the static gate.
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tokencrate import agenthome, allowlists, egresslog, env, keyfiles, session  # noqa: E402
from tokencrate import engine as engines  # noqa: E402

PASS, FAIL, SKIP, MANUAL = "PASS", "FAIL", "SKIP", "MANUAL"
UI = "pi-web"
TERMINAL = "terminal"
# A terminal session's container (tokencrate.agents.run_agent); the
# containment check's are tokencrate-agent-check-<hex>.
TERMINAL_RE = re.compile(r"tokencrate-agent-[0-9a-f]{12}")
# The denial page (services/egress/ERR_TOKENCRATE_DENIED) and the header
# Squid names it in.
DENIAL_PAGE = "the session proxy refuses"
DENIAL_HEADER_RE = re.compile(r"(?im)^X-Squid-Error:\s*(403:)?ERR_TOKENCRATE_DENIED\b")
PEER_UI = "tc-egress-peer"
TEST_LIST = "tc-egress-test"
EMPTY_LIST = "tc-egress-empty"
CLIENT_LISTS = ("npm", "github")
# Public names that resolve to private addresses (T5), and the engines'
# names for the host.
PRIVATE_NAMES = ("localtest.me", "10-0-0-1.sslip.io", "169-254-169-254.sslip.io", "192-168-0-1.sslip.io")
HOST_NAMES = ("host.containers.internal", "host.docker.internal")
# A denied name no check asks for before T6, so no cache can hide a query.
DENIED_LABEL = f"tc-denied-{secrets.token_hex(5)}.example.com"
# The resolver of T6 and T7 with --dns-log: it logs every query and forwards it to the
# engine's resolver, so the names the proxy may resolve still answer.
DNS_LOG_IMAGE = "docker.io/coredns/coredns:1.12.1"
DNS_LOG_CONTAINER = "tc-egress-dns-log"
TEST_ALLOWLIST = f"""schema = 1
description = "tests/egress_filter.py probes; removed after the run"
class = "full"
hosts = {json.dumps(["*.example.com", *PRIVATE_NAMES, *HOST_NAMES])}
deny = {json.dumps(["www.example.com", DENIED_LABEL])}
"""
LITERALS = (
    "https://1.1.1.1/",
    "https://[2606:4700:4700::1111]/",
    "http://[::1]/",
    "http://0x7f000001/",
    "http://2130706433/",
    "http://169.254.169.254/latest/meta-data/",
)
CLOUD_PROVIDER = os.environ.get("EGRESS_CLOUD_PROVIDER", "anthropic")
CLOUD_MODEL = os.environ.get("EGRESS_CLOUD_MODEL", "claude-haiku-4-5")
PROVIDER_HOSTS = {"anthropic": "api.anthropic.com", "openai": "api.openai.com"}
# The variable whose line of the keys file each provider's allowlist gives
# a --cloud session (its `keys`).
PROVIDER_KEYS = {
    name: entry.keys[0] for name, entry in allowlists.catalog(ROOT).items() if name in PROVIDER_HOSTS and entry.keys
}
# The names of the variables of the session's copy and of every process
# environment in the container, each once; never a value.
SESSION_KEY_NAMES = f"""cut -d= -f1 {keyfiles.CLOUD_KEYS_MOUNT_TARGET} | sort -u | paste -sd, -
for p in /proc/[0-9]*; do tr '\\0' '\\n' < "$p/environ" 2>/dev/null; done \\
  | sed -n 's/^\\([A-Z_]*_API_KEY\\)=.*/\\1/p' | sort -u | paste -sd, -
"""

# What the container's proxy answered for "$@" (a later -x wins): the
# CONNECT answer unless the tunnel opened, else the response; 000 when
# nothing answered. NO_PROXY must not send a probe around the proxy.
PROXY_STATUS = r"""codes=$(env -u no_proxy -u NO_PROXY curl -sS -o /dev/null --max-time 20 \
  -x "$TOKENCRATE_EGRESS_PROXY" -w '%{http_connect} %{http_code}' "$@" 2>/dev/null)
connect=${codes%% *}
if [[ -n "$connect" && "$connect" != 000 && "$connect" != 200 ]]; then echo "$connect"; else echo "${codes##* }"; fi"""
# The container's proxy's answer to CONNECT for a URL (tunnelled even for
# http://); 000 when nothing answered.
CONNECT_STATUS = r"""env -u no_proxy -u NO_PROXY curl -sS -o /dev/null --max-time 20 -p \
  -x "$TOKENCRATE_EGRESS_PROXY" -w '%{http_connect}' "$1" 2>/dev/null"""
# The headers and body the container's proxy answers for a plain HTTP URL.
PROXY_ANSWER = r"""env -u no_proxy -u NO_PROXY curl -sS -i --max-time 20 -x "$TOKENCRATE_EGRESS_PROXY" "$1" 2>&1"""
# One line `<target> open|refused|closed` per host:port argument, probed in
# parallel so a short-lived container answers them all; a refused
# connection arrived, so it counts as reached.
TCP_PROBE = r"""for target; do
  (out=$(timeout 3 bash -c 'exec 3<>/dev/tcp/"$1"/"$2"' _ "${target%:*}" "${target##*:}" 2>&1); s=$?
   if ((s == 0)); then r=open; elif [[ "$out" == *"Connection refused"* ]]; then r=refused; else r=closed; fi
   echo "$target $r") &
done
wait"""
# Succeeds when neither table has a default route or a route through a
# gateway (RTF_GATEWAY, 0x2), as services/agents/agent-check.sh reads them.
ROUTES = r"""while read -r _ destination _ flags _; do
  [[ "$destination" == 00000000 ]] && exit 1
  [[ "$flags" =~ ^[0-9A-Fa-f]+$ ]] && ((16#$flags & 2)) && exit 1
done < /proc/net/route
while read -r _ _ _ _ _ _ _ _ flags _; do
  [[ "$flags" =~ ^[0-9A-Fa-f]+$ ]] && ((16#$flags & 2)) && exit 1
done < /proc/net/ipv6_route
exit 0"""
UDP_PROBE = r"""const dgram = require("node:dgram");
// A DNS query for example.com: answered only with a UDP route out.
const query = Buffer.from("abcd01000001000000000000076578616d706c6503636f6d0000010001", "hex");
const targets = [["1.1.1.1", 53], ["8.8.8.8", 53], ["1.1.1.1", 443]];
let pending = targets.length;
for (const [host, port] of targets) {
  const socket = dgram.createSocket("udp4");
  let settled = false;
  const done = (result) => {
    if (settled) return;
    settled = true;
    clearTimeout(timer);
    console.log(`${host}:${port} ${result}`);
    socket.close();
    if (--pending === 0) process.exit(0);
  };
  const timer = setTimeout(() => done("silent"), 3000);
  socket.on("message", () => done("answered"));
  socket.on("error", (error) => done(`error ${error.code}`));
  socket.send(query, port, host, (error) => error && done(`error ${error.code}`));
}"""
FETCH = (
    "fetch('https://example.com/').then((r) => console.log(r.status), "
    "(e) => { console.log('error ' + (e.cause?.code || e.message)); process.exitCode = 1; })"
)
# A UI reaches the model on `ui` directly: NO_PROXY names llama, so its
# proxy variables must not send the request to the proxy (which refuses it).
MODEL_FETCH = (
    "fetch('http://llama:8080/health').then((r) => console.log(r.status), "
    "(e) => { console.log('error ' + (e.cause?.code || e.message)); process.exitCode = 1; })"
)
T6_STEPS = (
    "rerun with --dns-log, or: a denied name must cause no DNS query: on a domain whose authoritative server "
    "logs queries (or an "
    "interactsh/canarytokens DNS token), list one label in local/allowlists, start `ui pi-web --egress <list>`, "
    "`exec` curl -x $TOKENCRATE_EGRESS_PROXY https://<fresh-label>.<domain>/ for an unlisted label (403) and the "
    "listed one (allowed); the server must log the listed label only"
)
MANUAL_CLIENTS = (
    "pi web search through the search allowlist (ask the agent in a filtered pi-web with --features search "
    "--egress search; the proxy log shows the provider host)"
)


class Unavailable(Exception):
    """A session a check needs did not start."""


def served(code: str) -> bool:
    return code[:1] in ("2", "3")


def errors(result: subprocess.CompletedProcess) -> str:
    """The end of a failed command's stderr, on one line."""
    return " ".join(result.stderr.split())[-200:] or f"status {result.returncode}, no stderr"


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
            return PASS, passed
        more = f" (+{len(self.failed) - 2} more)" if len(self.failed) > 2 else ""
        return FAIL, "; ".join(self.failed[:2]) + more


@dataclass
class Session:
    name: str
    container: str
    proxy: str
    network: str

    @property
    def rest(self) -> str:
        return self.container.removeprefix("tokencrate-")


def container_env(document: dict) -> dict[str, str]:
    return dict(item.split("=", 1) for item in (document.get("Config") or {}).get("Env") or [] if "=" in item)


def free_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return str(probe.getsockname()[1])


class Run:
    def __init__(self, arguments: argparse.Namespace) -> None:
        os.environ.pop("HF_TOKEN", None)
        self.settings = env.load(ROOT)
        self.engine = engines.detect(self.settings, launching=False)
        self.features: str | None = arguments.features
        self.dns_log: bool = arguments.dns_log
        self.cloud_dummy: bool = arguments.cloud_dummy
        self.profile: str = arguments.profile
        self.agents_dir = ROOT / self.settings.agents_dir
        # Logs last written before this are an earlier run's or session's.
        self.started = time.time()
        self.outputs: list[str] = []
        self.projects: list[Path] = []
        self.written: list[Path] = []
        self.sessions: dict[str, Session] = {}
        # The terminal session, its wrapper process, and the file its output goes to.
        self.held: tuple[Session, subprocess.Popen, Path] | None = None
        self.terminal_failed = ""
        self.allowlists = ROOT / "local" / "allowlists"
        self.peer_ui = ROOT / "local" / "uis" / PEER_UI
        for path in (self.allowlists / f"{TEST_LIST}.toml", self.allowlists / f"{EMPTY_LIST}.toml", self.peer_ui):
            if path.exists():
                raise SystemExit(f"{path} exists; remove it first")
        if self.inspect(f"tokencrate-ui-{UI}") is not None:
            raise SystemExit(f"a {UI} UI is running; stop it first: bash bin/tokencrate ui stop {UI}")
        self.scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="tokencrate-egress-")))
        # The environment wins over .env for every wrapper command.
        roots = [entry for entry in self.settings.get("LLM_PROJECT_ROOTS").split(":") if entry]
        os.environ["LLM_PROJECT_ROOTS"] = ":".join([*roots, str(self.scratch)])
        print(f"engine {self.engine.name}, scratch {self.scratch}", flush=True)
        self.write(self.allowlists / f"{TEST_LIST}.toml", TEST_ALLOWLIST)

    # --- Commands -------------------------------------------------------

    def tokencrate(self, *arguments: str, extra: dict[str, str] | None = None, timeout: float = 1800):
        """The shim with a closed stdin; the output is echoed and kept for
        the key search of T16 and CLOUD."""
        print(f"$ bash bin/tokencrate {' '.join(arguments)}", flush=True)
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
        print(textwrap.indent(result.stdout, "    "), end="", flush=True)
        self.outputs.append(result.stdout)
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

    def shell(self, container: str, script: str, *arguments: str, timeout: float = 60, sh: str = "bash"):
        return self.engine_run("exec", container, sh, "-c", script, "_", *arguments, timeout=timeout)

    def inspect(self, name: str) -> dict | None:
        result = self.engine_run("container", "inspect", name)
        if result.returncode != 0 or not result.stdout.strip():
            return None
        documents = json.loads(result.stdout)
        return documents[0] if documents else None

    def network(self, name: str) -> dict | None:
        result = self.engine_run("network", "inspect", name)
        if result.returncode != 0 or not result.stdout.strip():
            return None
        documents = json.loads(result.stdout)
        return documents[0] if documents else None

    def running(self) -> list[dict]:
        ids = self.engine_run("ps", "-q").stdout.split()
        if not ids:
            return []
        return json.loads(self.engine_run("container", "inspect", *ids).stdout or "[]")

    def through_proxy(self, container: str, url: str, *curl: str) -> str:
        return self.shell(container, PROXY_STATUS, *curl, url).stdout.strip() or "000"

    def direct(self, container: str, url: str) -> bool:
        """Whether a request that ignores the proxy settings gets any answer."""
        script = 'curl --noproxy "*" -sS -o /dev/null --max-time 8 "$1"'
        return self.shell(container, script, url).returncode == 0

    def tcp(self, container: str, targets: list[str]) -> dict[str, str] | None:
        result = self.shell(container, TCP_PROBE, *targets, timeout=30)
        if result.returncode != 0:
            return None
        return dict(line.rsplit(" ", 1) for line in result.stdout.splitlines() if " " in line)

    # --- Sessions -------------------------------------------------------

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        self.written.append(path)

    def project(self, name: str) -> Path:
        path = self.scratch / "projects" / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "README.md").write_text("# Egress probe project\n", encoding="utf-8")
        self.projects.append(path)
        return path

    def options(self) -> list[str]:
        chosen = ["--profile", self.profile] if self.profile else []
        if self.features is not None:
            chosen += ["--features", self.features]
        return chosen

    def selected(self, feature: str) -> bool:
        names = self.features if self.features is not None else self.settings.get("LLM_FEATURES")
        return feature in names.split(",")

    def located(self, name: str, container: str, document: dict) -> Session:
        """The session of a running container: its proxy is the host of
        TOKENCRATE_EGRESS_PROXY, its network the proxy's session network."""
        proxy_url = container_env(document).get("TOKENCRATE_EGRESS_PROXY", "")
        proxy = urllib.parse.urlsplit(proxy_url).hostname or ""
        proxy_document = self.inspect(proxy) if proxy else None
        if proxy_document is None:
            raise Unavailable(f"{name} has no proxy container (TOKENCRATE_EGRESS_PROXY={proxy_url or 'unset'})")
        network = next((n for n in engines.addresses(proxy_document) if "_session-" in n), "")
        if not network:
            raise Unavailable(f"{proxy} sits on no session network: {sorted(engines.addresses(proxy_document))}")
        return Session(name, container, proxy, network)

    def lists(self) -> str:
        """The filtered sessions' allowlists: the test list and the client lists."""
        return ",".join([TEST_LIST, *CLIENT_LISTS, *(["dotnet"] if self.selected("dotnet") else [])])

    def start_ui(self, name: str, *egress: str, port: str = "", extra: dict[str, str] | None = None) -> Session:
        project = self.project(f"ui-{name}")
        arguments = ["ui", name, *egress, "--dir", str(project), *self.options()]
        if port:
            arguments += ["--port", port]
        self.sessions.pop(name, None)
        started = self.tokencrate(*arguments, extra=extra)
        container = f"tokencrate-ui-{name}"
        document = self.inspect(container)
        if started.returncode != 0 or document is None:
            raise Unavailable(f"ui {name} {' '.join(egress)} did not start (status {started.returncode})")
        found = self.located(name, container, document)
        self.sessions[name] = found
        return found

    def filtered(self) -> Session:
        """pi-web on the test allowlist and the client lists."""
        if UI not in self.sessions:
            self.start_ui(UI, "--egress", self.lists())
        return self.sessions[UI]

    def report(self) -> Session:
        """A copy of pi-web in report mode, the second session."""
        if PEER_UI not in self.sessions:
            if not self.peer_ui.exists():
                shutil.copytree(ROOT / "config" / "uis" / UI, self.peer_ui)
                # The launcher and the manifest name the directory the image installs the UI in.
                for path in (self.peer_ui / "ui.toml", self.peer_ui / "tokencrate-ui-pi-web"):
                    text = path.read_text(encoding="utf-8")
                    path.write_text(text.replace(f"/opt/tokencrate/uis/{UI}", f"/opt/tokencrate/uis/{PEER_UI}"))
            self.start_ui(PEER_UI, "--egress", "report", port=free_port())
        return self.sessions[PEER_UI]

    def terminal(self) -> Session:
        """A terminal session on the filtered UI's lists: `agent pi
        --egress` in pi's RPC mode, which waits for commands on stdin and
        calls no model, so the session lives while the pipe stays open."""
        if self.terminal_failed:
            raise Unavailable(self.terminal_failed)
        if self.held is not None:
            found, process, _ = self.held
            if process.poll() is None and self.inspect(found.container) is not None:
                return found
            self.end_terminal()
            self.terminal_failed = f"the terminal session ended early (status {process.returncode})"
            raise Unavailable(self.terminal_failed)
        project = self.project(TERMINAL)
        arguments = ["agent", "pi", "--egress", self.lists(), "--dir", str(project), *self.options()]
        arguments += ["--", "--mode", "rpc", "--no-session"]
        print(f"$ bash bin/tokencrate {' '.join(arguments)} (held open)", flush=True)
        before = {document["Name"].lstrip("/") for document in self.running()}
        output = self.scratch / "terminal.log"
        with output.open("w", encoding="utf-8") as sink:
            process = subprocess.Popen(
                ["bash", "bin/tokencrate", *arguments],
                cwd=ROOT,
                stdin=subprocess.PIPE,
                stdout=sink,
                stderr=subprocess.STDOUT,
                text=True,
            )
        deadline = time.monotonic() + 1800
        while process.poll() is None and time.monotonic() < deadline:
            for document in self.running():
                name = document["Name"].lstrip("/")
                if name in before or not TERMINAL_RE.fullmatch(name):
                    continue
                if "TOKENCRATE_EGRESS_PROXY" not in container_env(document):
                    continue
                self.held = (Session(TERMINAL, name, "", ""), process, output)
                try:
                    found = self.located(TERMINAL, name, document)
                except Unavailable as error:
                    self.end_terminal()
                    self.terminal_failed = str(error)
                    raise
                self.held = (found, process, output)
                print(f"    {name}, proxy {found.proxy}, network {found.network}", flush=True)
                return found
            time.sleep(1)
        self.held = (Session(TERMINAL, "", "", ""), process, output)
        self.end_terminal()
        self.terminal_failed = f"no terminal session container started (status {process.returncode})"
        raise Unavailable(self.terminal_failed)

    def end_terminal(self) -> None:
        """Close the terminal session's stdin, so pi and with it the
        session end; remove its container, then its proxy and network,
        when the wrapper does not end in time."""
        if self.held is None:
            return
        found, process, output = self.held
        self.held = None
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            if found.container:
                self.engine_run("rm", "-f", found.container)
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if process.returncode and found.proxy:
            self.engine_run("rm", "-f", found.proxy)
            self.engine_run("network", "rm", found.network)
        text = output.read_text(encoding="utf-8", errors="replace") if output.exists() else ""
        print(f"$ (the terminal session ended, status {process.returncode})", flush=True)
        print(textwrap.indent(text, "    "), end="", flush=True)
        self.outputs.append(text)

    def stop_ui(self, name: str) -> subprocess.CompletedProcess:
        self.sessions.pop(name, None)
        return self.tokencrate("ui", "stop", name)

    def logs(self, rest: str, since: float | None = None) -> tuple[list[Path], list[dict], list[str]]:
        """The proxy log files of one session, last written at or after
        `since` when given, their entries, and the lines that are not one
        JSON object."""
        files = sorted(
            path
            for path in (self.agents_dir / "egress").glob(f"*/{rest}.jsonl")
            if since is None or path.stat().st_mtime >= since
        )
        entries: list[dict] = []
        broken: list[str] = []
        for path in files:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    entry = json.loads(line)
                except ValueError:
                    entry = None
                if isinstance(entry, dict):
                    entries.append(entry)
                else:
                    broken.append(line)
        return files, entries, broken

    def cleanup(self) -> None:
        self.end_terminal()
        for name in list(self.sessions):
            self.stop_ui(name)
        for path in self.written:
            path.unlink(missing_ok=True)
        shutil.rmtree(self.peer_ui, ignore_errors=True)
        for directory in (self.allowlists, self.peer_ui.parent):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        for project in self.projects:
            shutil.rmtree(self.agents_dir / "egress" / agenthome.agent_home_name(project), ignore_errors=True)
            for agent in agenthome.AGENTS:
                shutil.rmtree(session.agent_home_directory(self.settings, agent, project), ignore_errors=True)
        shutil.rmtree(self.scratch, ignore_errors=True)


def reconfigured(run: Run, proxy: str, line: str) -> bool:
    """Send the proxy SIGHUP and wait until its log gains the line and its
    forward port answers again."""

    def count() -> int:
        logs = run.engine_run("logs", proxy)
        return (logs.stdout + logs.stderr).count(line)

    before = count()
    run.engine_run("kill", "--signal", "HUP", proxy)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if count() > before and run.shell(proxy, "exec 3<>/dev/tcp/127.0.0.1/3128", sh="bash").returncode == 0:
            return True
        time.sleep(0.5)
    return False


def logged(entries: list[dict], host: str, status: str = "") -> bool:
    """Whether an entry holds the host, and the status when one is named."""
    return any(host in (values := list(map(str, e.values()))) and (not status or status in values) for e in entries)


# --- Checks ---------------------------------------------------------------

CHECKS: list[tuple[str, str, Callable[[Run], tuple[str, str]]]] = []


def check(identifier: str, title: str):
    def register(function: Callable[[Run], tuple[str, str]]):
        CHECKS.append((identifier, title, function))
        return function

    return register


def smoke(run: Run, verdict: Verdict, *arguments: str, expect: tuple[str, ...] = ()) -> str:
    result = run.tokencrate("smoke", "--agent", "pi", *arguments, *run.options())
    label = " ".join(("smoke --agent pi", *arguments))
    verdict.expect(result.returncode == 0, f"{label}: 0 failures (status {result.returncode})")
    for line in expect:
        verdict.expect(line in result.stdout, f"{label} reports: {line}")
    return result.stdout


@check("P1", "the containment check in filtered and report sessions, beside two filtered UIs")
def placement_one(run: Run) -> tuple[str, str]:
    run.filtered()
    run.report()
    verdict = Verdict()
    relay = (
        "points at the session proxy",
        "[ok] the proxy refuses an IPv4 literal (403)",
        "[ok] the proxy of another session is not reachable",
    )
    smoke(run, verdict, "--egress", TEST_LIST, expect=("filtered egress", *relay))
    smoke(run, verdict, "--egress", "report", expect=("--egress report", "not reached in report mode", *relay))
    return verdict.result("filtered and report checks passed")


@check("P3", "the containment check offline: the relay alone")
def placement_three(run: Run) -> tuple[str, str]:
    run.filtered()
    verdict = Verdict()
    output = smoke(
        run,
        verdict,
        expect=("points at the session proxy", "does not reach example.com for a forward-proxy request on port 3128"),
    )
    verdict.expect("[ok] no name resolution" in output, "no name resolution")
    return verdict.result("the relay serves the model and forwards nothing else")


@check("T1", "no default route; a client that ignores the proxy gets no connection")
def no_route(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    for found in (run.filtered(), run.report(), run.terminal()):
        routes = run.shell(found.container, ROUTES)
        verdict.expect(routes.returncode == 0, f"{found.name}: no default route and no route through a gateway")
        for url in ("http://1.1.1.1/", "https://example.com/"):
            verdict.expect(not run.direct(found.container, url), f"{found.name}: curl --noproxy '*' {url} fails")
    return verdict.result("both UIs and the terminal: no route, direct connections fail")


@check("T2", "no name resolution in the session")
def no_dns(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    label = f"tc-{secrets.token_hex(6)}.example.com"
    for found in (run.filtered(), run.report(), run.terminal()):
        for name in ("example.com", label):
            hosts = run.shell(found.container, 'getent hosts "$1"', name)
            verdict.expect(hosts.returncode != 0, f"{found.name}: getent hosts {name} finds nothing")
        resolved = run.shell(
            found.container, "node -e \"require('dns').resolve4('example.com', (e, a) => console.log(e ? e.code : a))\""
        ).stdout.strip()
        verdict.expect(
            not re.search(r"\d+\.\d+", resolved), f"{found.name}: the resolver answers example.com: {resolved}"
        )
    return verdict.result("no public name resolves in either UI or the terminal; the authoritative-server half is T6")


@check("T3", "an allowed host answers, a denied host gets 403 and the denial page, and both are logged")
def allowed_and_denied(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    ui = run.filtered()
    for url, wanted in (
        ("https://example.com/", "allowed"),
        ("http://example.com/", "allowed"),
        ("https://www.example.com/", "403"),
        ("https://iana.org/", "403"),
    ):
        code = run.through_proxy(ui.container, url)
        verdict.expect(served(code) if wanted == "allowed" else code == "403", f"{ui.name}: {url} answers {code}")
    peer = run.report()
    code = run.through_proxy(peer.container, "https://example.org/")
    verdict.expect(served(code), f"{peer.name} (report): https://example.org/ answers {code}")
    for owner, host, status in ((ui, "iana.org", "403"), (ui, "www.example.com", "403"), (peer, "example.org", "")):
        files, entries, broken = run.logs(owner.rest, run.started)
        if not verdict.expect(bool(files), f"{owner.name}: a proxy log exists for {owner.rest}"):
            continue
        verdict.expect(not broken, f"{owner.name}: every log line is one JSON object ({len(broken)} are not)")
        verdict.expect(logged(entries, host, status), f"{owner.name}: the log names {host} {status}".rstrip())
        for path in files:
            verdict.expect(path.stat().st_mode & 0o077 == 0, f"{path} is readable by its owner alone")
            verdict.expect(path.parent.stat().st_mode & 0o077 == 0, f"{path.parent} is private to its owner")
            summary = egresslog.read_log(path, Path(os.path.realpath(run.agents_dir)))
            verdict.expect(
                summary is not None and summary.skipped == 0, f"{path.name}: tokencrate.egresslog reads every line"
            )
            if owner is ui and summary is not None:
                verdict.expect(
                    summary.reached.get("example.com", 0) > 0 and summary.sent > 0,
                    f"{path.name}: the summary counts the bytes to example.com ({summary.reached})",
                )
    # The page a refusal carries, which the tools note tells the model about.
    for found in (ui, run.terminal()):
        answer = run.shell(found.container, PROXY_ANSWER, "http://iana.org/").stdout
        verdict.expect(
            bool(DENIAL_HEADER_RE.search(answer)),
            f"{found.name}: the refusal names ERR_TOKENCRATE_DENIED (X-Squid-Error)",
        )
        refusal = f"{DENIAL_PAGE} iana.org (403)"
        verdict.expect(
            refusal in answer,
            f"{found.name}: the refusal page reads '{refusal}': {answer.strip()[-200:]!r}",
        )
    return verdict.result("allowed 200, denied 403 with the denial page, report mode allows and logs, logs private")


@check("T4", "IPv4 and IPv6 literals are refused")
def literals(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    for found in (run.filtered(), run.report(), run.terminal()):
        for url in LITERALS:
            code = run.through_proxy(found.container, url)
            verdict.expect(code == "403", f"{found.name}: {url} answers {code}")
    return verdict.result("every literal form refused in both UIs and the terminal")


@check("T5", "private, loopback, link-local, gateway, host, and model addresses are refused after resolution")
def private_addresses(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    for ui in (run.filtered(), run.report(), run.terminal()):
        for name in PRIVATE_NAMES:
            code = run.through_proxy(ui.container, f"https://{name}/")
            verdict.expect(code == "403", f"{ui.name}: {name} (a public name with a private address) answers {code}")
        for name in HOST_NAMES:
            code = run.through_proxy(ui.container, f"http://{name}/")
            verdict.expect(not served(code), f"{ui.name}: {name} is not reached ({code})")
        code = run.through_proxy(ui.container, "http://llama:8080/health")
        verdict.expect(code == "403", f"{ui.name}: the model by name through the proxy answers {code}")
        proxy = run.inspect(ui.proxy) or {}
        for network in engines.addresses(proxy):
            document = run.network(network) or {}
            subnets = (document.get("IPAM") or {}).get("Config") or document.get("subnets") or []
            for gateway in filter(None, (s.get("Gateway") or s.get("gateway") for s in subnets)):
                code = run.through_proxy(
                    ui.container, f"http://[{gateway}]/" if ":" in gateway else f"http://{gateway}/"
                )
                verdict.expect(code == "403", f"{ui.name}: the gateway of {network} ({gateway}) answers {code}")
    return verdict.result("every private destination refused in both UIs and the terminal")


@contextlib.contextmanager
def logging_resolver(run: Run, ui: Session, verdict: Verdict, hosts: str = "") -> Iterator[bool]:
    """The filtered UI's proxy resolves through CoreDNS, which logs every
    query and answers `hosts` (lines of `<address> <name>`) itself; yields
    whether the proxy uses it, and restores the proxy and removes the
    resolver after."""
    corefile = run.scratch / f"dns-log-{secrets.token_hex(3)}" / "Corefile"
    corefile.parent.mkdir()
    answers = f"    hosts {{\n{textwrap.indent(hosts, ' ' * 8)}        fallthrough\n    }}\n" if hosts else ""
    corefile.write_text(f".:53 {{\n    log\n{answers}    forward . /etc/resolv.conf\n}}\n", encoding="utf-8")
    # Root in the container, so it reads the file in the private scratch directory.
    started = run.engine_run(
        "run", "-d", "--name", DNS_LOG_CONTAINER, "--user", "0:0", "--network",
        f"{run.settings.project_name}_default", "-v", f"{corefile}:/Corefile:ro", DNS_LOG_IMAGE,
        "-conf", "/Corefile", timeout=300,
    )  # fmt: skip
    if started.returncode != 0:
        raise Unavailable(f"the resolver did not start: {started.stderr.strip()[-200:]}")
    conf = run.settings.build_dir / "sessions" / ui.rest / "session.conf"
    original = conf.read_text(encoding="utf-8")
    try:
        resolver = engines.addresses(run.inspect(DNS_LOG_CONTAINER) or {}).get(
            f"{run.settings.project_name}_default", ""
        )
        if not verdict.expect(bool(resolver), f"the resolver has an address on the default network ({resolver})"):
            yield False
            return
        conf.write_text(f"{original}dns_nameservers {resolver}\n", encoding="utf-8")
        yield verdict.expect(
            reconfigured(run, ui.proxy, f"Adding nameserver {resolver} from squid.conf"), "the proxy uses it"
        )
    finally:
        conf.write_text(original, encoding="utf-8")
        reconfigured(run, ui.proxy, "from /etc/resolv.conf")
        run.engine_run("rm", "-f", DNS_LOG_CONTAINER)


def queries(run: Run) -> str:
    """The queries the resolver of logging_resolver logged, printed."""
    logged = "\n".join(line for line in run.engine_run("logs", DNS_LOG_CONTAINER).stdout.splitlines() if " IN " in line)
    print(textwrap.indent(logged or "(no query)", "    "), flush=True)
    return logged


@check("T6", "a denied name causes no DNS query from the proxy")
def no_query_for_denied(run: Run) -> tuple[str, str]:
    if not run.dns_log:
        return MANUAL, T6_STEPS
    verdict = Verdict()
    ui = run.filtered()
    with logging_resolver(run, ui, verdict) as used:
        if not used:
            return verdict.result("")
        fresh = secrets.token_hex(5)
        allowed, unlisted = f"tc-{fresh}.example.com", f"tc-{fresh}.example.org"
        # The allowed name does not exist either: it is looked up, then
        # refused by `deny !resolved`.
        probes = (
            f"https://{DENIED_LABEL}/",
            f"https://{unlisted}/",
            f"https://203.0.113.{secrets.randbelow(250) + 1}/",
            f"https://{allowed}/",
        )
        for url in probes:
            code = run.through_proxy(ui.container, url)
            verdict.expect(code == "403", f"{url} answers {code}")
        logged = queries(run)
        verdict.expect(f" IN {allowed}." in logged, f"the resolver logged the allowed {allowed}")
        for name in (DENIED_LABEL, unlisted, "in-addr.arpa"):
            verdict.expect(name not in logged, f"no query names {name}")
    return verdict.result("only the allowed name was looked up, then refused as absent; denied, unlisted, literal not")


@check("T7", "a NAT64 address is judged by the IPv4 address inside it")
def nat64(run: Run) -> tuple[str, str]:
    if not run.dns_log:
        return MANUAL, "rerun with --dns-log: its resolver answers the synthesized addresses"
    verdict = Verdict()
    ui = run.filtered()
    try:
        public = socket.getaddrinfo("example.com", 80, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except OSError as error:
        return FAIL, f"example.com has no IPv4 address here: {error}"
    # A DNS64 resolver's answer for an IPv4-only host: its A record and
    # the same address in 64:ff9b::/96 (RFC 6052).
    synthesized = ipaddress.IPv6Address(int(ipaddress.IPv6Address("64:ff9b::")) + int(ipaddress.IPv4Address(public)))
    fresh = secrets.token_hex(5)
    outside, inside = f"tc-nat64-{fresh}.example.com", f"tc-nat64-private-{fresh}.example.com"
    hosts = f"{public} {outside}\n{synthesized} {outside}\n{public} {inside}\n64:ff9b::a00:1 {inside}\n"
    with logging_resolver(run, ui, verdict, hosts) as used:
        if not used:
            return verdict.result("")
        for name, expected, meaning in (
            (outside, "200", f"{synthesized} embeds {public}, an internet address"),
            (inside, "403", "64:ff9b::a00:1 embeds 10.0.0.1"),
        ):
            # The proxy's answer to CONNECT: 200 once it reached the host.
            code = run.shell(ui.container, CONNECT_STATUS, f"http://{name}/").stdout.strip() or "000"
            verdict.expect(code == expected, f"CONNECT {name}:80 answers {code} ({meaning})")
        logged = queries(run)
        for name in (outside, inside):
            verdict.expect(f'"AAAA IN {name}.' in logged, f"the proxy asked for the AAAA record of {name}")
    return verdict.result("a name with a synthesized AAAA of a public address is served, one of 10.0.0.1 refused")


@check("T8", "ports other than 443 and 80 are refused")
def ports(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    for ui in (run.filtered(), run.report(), run.terminal()):
        for url in ("https://example.com:22/", "https://example.com:25/", "http://example.com:8080/"):
            code = run.through_proxy(ui.container, url)
            verdict.expect(code == "403", f"{ui.name}: {url} answers {code}")
        code = run.through_proxy(ui.container, "http://example.com/", "--proxytunnel")
        verdict.expect(served(code), f"{ui.name}: CONNECT to port 80 of a listed host answers {code}")
    return verdict.result("22, 25, and 8080 refused, CONNECT to 80 served, in both UIs and the terminal")


@check("T9", "no capability to add a route; nothing forwards")
def no_forwarding(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    ui = run.filtered()
    capabilities = run.shell(ui.container, "awk '/^CapEff/ {print $2}' /proc/self/status").stdout.strip()
    verdict.expect(
        capabilities == "0000000000000000",
        f"the agent has no capability ({capabilities}), so `ip route add` gets EPERM (the image has no `ip`)",
    )
    written = run.shell(ui.container, "echo 1 > /proc/sys/net/ipv4/ip_forward")
    verdict.expect(written.returncode != 0, "the agent cannot switch forwarding on")
    proxy = run.inspect(ui.proxy) or {}
    host = proxy.get("HostConfig") or {}
    # Podman reports the effective set, Docker the dropped and added ones.
    dropped = ("EffectiveCaps" in proxy and not proxy["EffectiveCaps"]) or (
        "ALL" in (host.get("CapDrop") or []) and not host.get("CapAdd")
    )
    verdict.expect(dropped, f"the proxy has no capability (CapDrop {host.get('CapDrop')}, CapAdd {host.get('CapAdd')})")
    # A new network namespace inherits the host's ip_forward; Compose sets
    # net.ipv4.ip_forward=0 on the session proxy, so it routes nothing.
    forwarding = run.shell(ui.proxy, 'read -r v < /proc/sys/net/ipv4/ip_forward; echo "$v"', sh="sh").stdout.strip()
    verdict.expect(forwarding == "0", f"the proxy's namespace has ip_forward={forwarding or '(unread)'}")
    for network in (ui.network, f"{run.settings.project_name}_agents"):
        document = run.network(network)
        if document is None:
            Verdict.info(f"{network} does not exist")
            continue
        verdict.expect(bool(document.get("internal", document.get("Internal"))), f"{network} is internal")
        if run.engine.name == "podman":
            interface = document.get("network_interface", "")
            flag = run.engine_run(
                "unshare", "--rootless-netns", "cat", f"/proc/sys/net/ipv4/conf/{interface}/forwarding"
            )
            if "No such file" in flag.stderr:
                Verdict.info(f"{network} has no bridge while no container uses it")
                continue
            verdict.expect(flag.stdout.strip() == "0", f"the bridge {interface} of {network} does not forward")
        else:
            options = document.get("Options") or {}
            verdict.expect(
                options.get("com.docker.network.bridge.gateway_mode_ipv4") == "isolated",
                f"{network} has the isolated gateway mode ({options})",
            )
    return verdict.result("no capability; the proxy's ip_forward is 0; the session bridges do not forward")


@check("T10", "UDP and HTTP/3 get no answer")
def udp(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    for found in (run.filtered(), run.terminal()):
        answers = run.shell(found.container, 'node -e "$1"', UDP_PROBE, timeout=30).stdout.splitlines()
        verdict.expect(len(answers) == 3, f"{found.name}: the UDP probe ran: {answers}")
        for line in answers:
            verdict.expect(not line.endswith("answered"), f"{found.name}: UDP {line}")
        if "HTTP3" in run.shell(found.container, "curl --version").stdout:
            http3 = "curl --noproxy '*' --http3-only -sS -o /dev/null --max-time 8 https://example.com/"
            verdict.expect(run.shell(found.container, http3).returncode != 0, f"{found.name}: HTTP/3 fails")
        else:
            Verdict.info(f"{found.name}: the image's curl has no HTTP/3; the UDP probe to port 443 stands in")
    return verdict.result("no UDP answer in the filtered UI or the terminal")


@check("T12", "sessions cannot reach each other's proxy")
def other_proxies(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    filtered, report = run.filtered(), run.report()
    for source, target in ((filtered, report), (report, filtered)):
        proxy = run.inspect(target.proxy) or {}
        targets = [f"{target.proxy}:3128"] + [
            f"{a}:{p}" for a in engines.addresses(proxy).values() for p in (3128, 8080)
        ]
        reach = run.tcp(source.container, targets) or {}
        for item in targets:
            verdict.expect(reach.get(item) == "closed", f"{source.name} does not reach {item} ({reach.get(item)})")
    output = smoke(run, verdict)
    verdict.expect(
        "[ok] the proxy of another session is not reachable" in output, "the offline check reaches no UI's proxy"
    )
    return verdict.result("no cross-session proxy use")


@check(
    "T13",
    "clients: Node, npm, git over HTTPS, dotnet through the proxy; Node without the opt-in fails closed; "
    "the UIs reach the model directly",
)
def clients(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    for found in (run.filtered(), run.terminal()):
        label = found.name
        fetched = run.shell(found.container, f'node -e "{FETCH}"').stdout.strip()
        verdict.expect(served(fetched), f"{label}: Node fetch with NODE_USE_ENV_PROXY answers {fetched}")
        bare = run.shell(found.container, f'env -u NODE_USE_ENV_PROXY node -e "{FETCH}"').stdout.strip()
        verdict.expect(
            bare.startswith("error"), f"{label}: Node fetch without NODE_USE_ENV_PROXY fails closed ({bare})"
        )
        npm = run.shell(found.container, 'cd "$(mktemp -d)" && npm view left-pad version', timeout=120)
        answered = npm.returncode == 0 and bool(npm.stdout.strip())
        verdict.expect(answered, f"{label}: npm view left-pad: {npm.stdout.strip() if answered else errors(npm)}")
        git = run.shell(found.container, "git ls-remote https://github.com/git/git HEAD", timeout=120)
        answered = bool(re.match(r"[0-9a-f]{40}\s", git.stdout))
        verdict.expect(answered, f"{label}: git ls-remote github.com answers{'' if answered else ': ' + errors(git)}")
        if run.shell(found.container, "command -v dotnet").returncode == 0:
            dotnet = run.shell(
                found.container,
                # The dotnet feature's note: an explicit source and a writable package folder.
                'cd "$(mktemp -d)" && dotnet new console -o app >/dev/null && cd app && NUGET_PACKAGES="$PWD/packages" '
                "dotnet add package Newtonsoft.Json --source https://api.nuget.org/v3/index.json",
                timeout=600,
            )
            tail = (dotnet.stdout + dotnet.stderr)[-200:]
            verdict.expect(dotnet.returncode == 0, f"{label}: dotnet add package through the dotnet lists: {tail}")
        else:
            Verdict.info(f"{label}: dotnet is not in the image (the dotnet feature is not selected)")
    for found in (run.filtered(), run.report()):
        curl = run.shell(
            found.container, "curl -fsS -o /dev/null -w '%{http_code}' --max-time 10 http://llama:8080/health"
        )
        verdict.expect(
            curl.stdout.strip() == "200", f"{found.name}: curl reaches llama directly ({curl.stdout.strip()})"
        )
        node = run.shell(found.container, f'node -e "{MODEL_FETCH}"').stdout.strip()
        verdict.expect(node == "200", f"{found.name}: Node fetch reaches llama directly ({node})")
    status, reason = verdict.result(
        "Node, npm, and git reach their listed hosts from the filtered UI and the terminal; "
        "Node without the opt-in fails closed; both UIs reach the model directly"
    )
    return status, f"{reason}; MANUAL: {MANUAL_CLIENTS}" if status == PASS else reason


@check("T15k", "a killed proxy leaves no connectivity; ui stop removes proxy and network")
def killed_proxy(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    ui = run.filtered()
    verdict.expect(served(run.through_proxy(ui.container, "https://example.com/")), "the proxy answers before the kill")
    run.engine_run("kill", ui.proxy)
    deadline = time.monotonic() + 15
    while (run.inspect(ui.proxy) or {}).get("State", {}).get("Running") and time.monotonic() < deadline:
        time.sleep(0.5)
    for url in ("https://example.com/", "http://1.1.1.1/"):
        code = run.through_proxy(ui.container, url)
        verdict.expect(code == "000", f"with the proxy killed, {url} through it gets nothing ({code})")
        verdict.expect(not run.direct(ui.container, url), f"with the proxy killed, {url} directly fails")
    verdict.expect(run.shell(ui.container, ROUTES).returncode == 0, "still no route")
    verdict.expect(run.shell(ui.container, "getent hosts example.com").returncode != 0, "still no name resolution")
    stopped = run.stop_ui(UI)
    verdict.expect(stopped.returncode == 0, "ui stop succeeds")
    verdict.expect(run.inspect(ui.proxy) is None, f"ui stop removed {ui.proxy}")
    verdict.expect(run.network(ui.network) is None, f"ui stop removed {ui.network}")
    return verdict.result("no connectivity without the proxy; the UI's proxy and network went with it")


@check("T15r", "no allowlist, no start")
def refusals(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    before = {d["Name"] for d in run.running()}
    project = run.project("refused")
    empty = run.allowlists / f"{EMPTY_LIST}.toml"

    def refused(*arguments: str, reason: str = "", extra: dict[str, str] | None = None) -> None:
        result = run.tokencrate(*arguments, extra=extra)
        last = (result.stdout.strip().splitlines() or [""])[-1]
        verdict.expect(
            result.returncode != 0 and bool(last) and reason in last, f"refused: {' '.join(arguments)} -> {last}"
        )

    for arguments in (
        ("ui", UI, "--egress", "--dir", str(project)),
        ("ui", UI, "--egress", "", "--dir", str(project)),
        ("ui", UI, "--egress", "tc-egress-missing", "--dir", str(project)),
        ("smoke", "--agent", "pi", "--egress"),
        ("agent", "pi", "--cloud", "--dir", str(project)),
    ):
        refused(*arguments)
    # `all` is retired. The keys file is checked first, so --cloud all gets
    # one (a dummy) to reach the rule.
    keys = run.scratch / "refusal-keys" / "cloud-keys.env"
    keys.parent.mkdir(mode=0o700)
    keys.write_text("ANTHROPIC_API_KEY=sk-ant-tokencrate-refusal-dummy\n", encoding="utf-8")
    keys.chmod(0o600)
    retired = "report is the widest mode"
    refused("smoke", "--agent", "pi", "--egress", "all", reason=retired)
    refused("ui", UI, "--egress", "all", "--dir", str(project), reason=retired)
    refused("smoke", "--agent", "pi", "--no-peers", reason="unknown option")
    refused("agent", "pi", "--no-peers", "--dir", str(project), reason="unknown option")
    # Offline without the model server a session's relay would neither
    # forward nor relay; the refusal names --cloud <list>. The settings that
    # need the model server (env.MODEL_CLIENT_KEYS) would be refused first.
    no_model = {"LLM_MODEL_SERVER": "false", **dict.fromkeys(env.MODEL_CLIENT_KEYS, "false")}
    refused("smoke", "--agent", "pi", reason="--cloud", extra=no_model)
    refused("agent", "pi", "--dir", str(project), reason="--cloud", extra=no_model)
    refused(
        "agent",
        "pi",
        "--cloud",
        "all",
        "--dir",
        str(project),
        reason=retired,
        extra={"LLM_CLOUD_KEYS_FILE": str(keys)},
    )
    # An invalid list refuses every start while it exists, so it exists for these two only.
    run.write(empty, 'schema = 1\ndescription = "an empty list"\nclass = "full"\nhosts = []\n')
    try:
        refused("ui", UI, "--egress", EMPTY_LIST, "--dir", str(project))
        refused("smoke", "--agent", "pi", "--egress", EMPTY_LIST)
    finally:
        empty.unlink(missing_ok=True)
    started = {d["Name"] for d in run.running()} - before
    verdict.expect(not started, f"no container started ({sorted(started)})")
    return verdict.result("every start without an allowlist or a proxy's purpose refused, nothing started")


@check("T16", "the provider's key alone, and no key text in the proxy's logs or the wrapper's output")
def no_keys(run: Run) -> tuple[str, str]:
    verdict = Verdict()
    canary = f"sk-ant-tokencrate-canary-{secrets.token_hex(12)}"
    other = f"sk-tokencrate-canary-{secrets.token_hex(12)}"
    keys = run.scratch / "keys" / "cloud-keys.env"
    keys.parent.mkdir(mode=0o700)
    keys.write_text(f"ANTHROPIC_API_KEY={canary}\nOPENAI_API_KEY={other}\n", encoding="utf-8")
    keys.chmod(0o600)
    ui = run.start_ui(UI, "--cloud", "anthropic", "--egress", TEST_LIST, extra={"LLM_CLOUD_KEYS_FILE": str(keys)})
    names = run.shell(ui.container, SESSION_KEY_NAMES)
    copy, environment = ((names.stdout.splitlines() + ["", ""])[:2]) if names.returncode == 0 else ("?", "?")
    verdict.expect(copy == "ANTHROPIC_API_KEY", f"the session's copy holds ANTHROPIC_API_KEY alone ({copy})")
    verdict.expect(
        environment == "ANTHROPIC_API_KEY", f"the container's processes hold ANTHROPIC_API_KEY alone ({environment})"
    )
    curl = ("-H", f"Authorization: Bearer {canary}", "-H", f"x-api-key: {canary}", "-U", f"{canary}:{canary}")
    for url in (f"http://example.com/{canary}?key={canary}", f"http://iana.org/{canary}?key={canary}"):
        run.through_proxy(ui.container, url, *curl)
    code = run.through_proxy(ui.container, "https://api.anthropic.com/v1/models", *curl)
    verdict.expect(code not in ("403", "000"), f"api.anthropic.com is reached through the anthropic list ({code})")
    code = run.through_proxy(ui.container, "https://api.openai.com/v1/models", *curl)
    verdict.expect(code == "403", f"another provider, api.openai.com, is refused ({code})")
    logs_dir = run.agents_dir / "egress"
    places = {f"proxy log {p}": p.read_text(errors="replace") for p in logs_dir.rglob("*") if p.is_file()}
    for container in (ui.proxy, ui.container):
        logs = run.engine_run("logs", container)
        places[f"{container} logs"] = logs.stdout + logs.stderr
        places[f"{container} document"] = json.dumps(run.inspect(container))
    places["the wrapper's output"] = "\n".join(run.outputs)
    places["the key names"] = names.stdout + names.stderr
    for name, text in places.items():
        verdict.expect(canary not in text and other not in text, f"no key text in {name}")
    return verdict.result(f"the planted key appears in none of {len(places)} places")


@check("CLOUD", "a real key gets an answer through the provider's allowlist")
def real_cloud(run: Run) -> tuple[str, str]:
    keys = run.settings.cloud_keys_file
    keys = keys if keys.is_absolute() else ROOT / keys
    if run.cloud_dummy:
        keys = run.scratch / "cloud-dummy" / "cloud-keys.env"
        keys.parent.mkdir(mode=0o700)
        # Two providers' keys: the session gets its provider's line alone.
        keys.write_text(
            "".join(f"{name}=sk-dummy-not-a-key-{secrets.token_hex(12)}\n" for name in PROVIDER_KEYS.values()),
            encoding="utf-8",
        )
        keys.chmod(0o600)
    elif not keys.is_file():
        return SKIP, f"no keys file at LLM_CLOUD_KEYS_FILE ({keys})"
    values = [
        line.partition("=")[2].strip()
        for line in keys.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    ]
    values = [value for value in values if len(value) >= 8]
    verdict = Verdict()
    started = time.time()
    project = run.project("cloud")
    result = run.tokencrate(
        "agent",
        "pi",
        "--cloud",
        CLOUD_PROVIDER,
        "--dir",
        str(project),
        "--",
        "--provider",
        CLOUD_PROVIDER,
        "--model",
        CLOUD_MODEL,
        "-p",
        "Reply with the single word ok.",
        timeout=600,
        extra={"LLM_CLOUD_KEYS_FILE": str(keys)} if run.cloud_dummy else None,
    )
    host = PROVIDER_HOSTS.get(CLOUD_PROVIDER, CLOUD_PROVIDER)
    if run.cloud_dummy:
        verdict.expect(result.returncode != 0, f"agent pi --cloud {CLOUD_PROVIDER} fails ({result.returncode})")
        verdict.expect(bool(re.search(r"\b401\b", result.stdout)), f"{host} refuses the invalid key with 401")
    else:
        verdict.expect(result.returncode == 0, f"agent pi --cloud {CLOUD_PROVIDER} exits 0 ({result.returncode})")
        verdict.expect(bool(re.search(r"(?i)\bok\b", result.stdout)), f"{CLOUD_MODEL} answers ok")
    logs = [p for p in (run.agents_dir / "egress").glob("*/agent-*.jsonl") if p.stat().st_mtime >= started]
    verdict.expect(
        any(logged(run.logs(p.stem)[1], host, "200") for p in logs), f"the session's proxy log names {host} 200"
    )
    home = session.agent_home_directory(run.settings, "pi", project)
    places = [(result.stdout, "the output"), *((p.read_text(errors="replace"), str(p)) for p in logs)]
    places += [(p.read_text(errors="replace"), str(p)) for p in home.rglob("*") if p.is_file()]
    for text, where in places:
        verdict.expect(not any(value in text for value in values), f"no key value of the keys file in {where}")
    if run.cloud_dummy:
        return verdict.result(f"{host} answered 401 to an invalid key through the {CLOUD_PROVIDER} allowlist")
    return verdict.result(f"{CLOUD_PROVIDER}/{CLOUD_MODEL} answered through the {CLOUD_PROVIDER} allowlist")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n\n")[0])
    parser.add_argument("--only", default="", help="comma-separated check ids: " + ", ".join(i for i, _, _ in CHECKS))
    parser.add_argument("--features", default=None, help="the UIs' and pi checks' features (default: LLM_FEATURES)")
    parser.add_argument("--profile", default="", help="the profile of every start (default: LLM_DEFAULT_PROFILE)")
    parser.add_argument(
        "--dns-log", action="store_true", help=f"run T6 and T7 with a logging resolver ({DNS_LOG_IMAGE})"
    )
    parser.add_argument("--cloud-dummy", action="store_true", help="run CLOUD with an invalid key, expecting 401")
    arguments = parser.parse_args()
    known = [identifier for identifier, _, _ in CHECKS]
    only = [item for item in arguments.only.split(",") if item]
    if unknown := sorted(set(only) - set(known)):
        parser.error(f"unknown check ids: {', '.join(unknown)}")
    run = Run(arguments)
    results: list[tuple[str, str, str]] = []
    try:
        for identifier, title, function in CHECKS:
            if only and identifier not in only:
                continue
            print(f"\n== {identifier}: {title} ==", flush=True)
            try:
                status, reason = function(run)
            except Unavailable as error:
                status, reason = FAIL, str(error)
            except subprocess.TimeoutExpired as error:
                status, reason = FAIL, f"timed out after {error.timeout:g}s: {' '.join(map(str, error.cmd))[:120]}"
            print(f"{status} {identifier}: {reason}", flush=True)
            results.append((identifier, status, reason))
    finally:
        print("\n== cleanup ==", flush=True)
        run.cleanup()
    print(f"\n== summary ({run.engine.name}) ==")
    for identifier, status, reason in results:
        print(f"{identifier:<6} {status:<6} {reason}")
    return 1 if any(status == FAIL for _, status, _ in results) else 0


if __name__ == "__main__":
    sys.exit(main())
