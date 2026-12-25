#!/usr/bin/env python3
"""Runtime contract of every container the project starts, on the engine
bin/tokencrate selects, and an inspect snapshot of those starts.

Each start runs through the public CLI (`bash bin/tokencrate ...`);
while it runs, every container of the Compose project that it adds is
inspected. Each must carry the hardening of its service: a read-only
root, an init process, no capability (none added, all dropped, and none
effective or bounding for its first process, which the host's /proc
shows), no privilege gain, the host user, the memory limit (the agent
services' LLM_AGENT_MEMORY_LIMIT, no other service has one) and process
limit of its service, and `net.ipv4.ip_forward=0` where the service sets
it. Every port the engine publishes is bound to 127.0.0.1 alone: the
host connects to it there, and a connection to each of the host's other
addresses on that port fails.

The starts, each a snapshot entry:

    up                       the running stack (llama, llama-forward)
    agent-offline            smoke --agent pi
    agent-npm-publish        smoke --agent pi --egress npm --publish 47001
    agent-report             smoke --agent pi --egress report
    pi-web-offline           ui pi-web, then ui stop
    pi-web-filtered-publish  ui pi-web --egress npm --publish 47002, then ui stop
    judge-up                 up with LLM_JUDGE_SERVER=true (--judge)
    judge-offline            smoke --agent pi --features judge (--judge)

`--judge` needs the weights of the judge service (kev-4b-q4-k-m, or a
stand-in file at its path) and leaves the judge running unless `--down`
follows. `--down` ends with `down` and checks that no container and no
network of the project is left.

`--snapshot out.json` writes each start's containers and networks as the
engine inspects them, normalised so that two runs of one tree on one
engine are equal: IDs, timestamps, addresses, MAC addresses, state,
random name parts, and the scratch paths are replaced or dropped, and
environment lists and mounts are sorted. A later tree's snapshot is
compared to it with `diff`.

Run it after `up`, with no pi-web UI running, on each engine (Docker
Engine with CONTAINER_ENGINE=docker DOCKER_CONTEXT=default):

    python3 tests/engine_contract.py [--only starts] [--features names] [--judge] [--down] [--snapshot out.json]

Each container prints one line per expectation and the status is 1 when
one failed. It removes the UIs, the scratch projects, and their agent
homes it created. The module name keeps it out of the `test_*` discovery
of the static gate.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.egress_filter import Verdict  # noqa: E402
from tokencrate import agenthome, env, features, session  # noqa: E402
from tokencrate import engine as engines  # noqa: E402
from tokencrate.engine import PROJECT_LABEL, SERVICE_LABEL, WRAPPER_LABEL  # noqa: E402

UI = "pi-web"
AGENT_PUBLISH = "47001"
UI_PUBLISH = "47002"
# A fixed host port per UI start keeps the snapshot's port table equal
# between runs.
UI_PORTS = {"pi-web-offline": "47010", "pi-web-filtered-publish": "47011"}
AGENT_SERVICES = ("agent-pi", "agent-ui")
# compose.yaml's `pids_limit` of the services with a fixed one.
FIXED_PIDS = {name: 64 for name in ("llama-forward", "judge-forward", "port-forward", "ui-forward", "session-proxy")}
# The services whose namespace routes nothing (compose.yaml `sysctls`).
NO_FORWARDING = ("llama-forward", "judge-forward", "port-forward", "session-proxy")
# Each start after `up` and what it adds to its command (`smoke --agent pi`,
# `ui pi-web`, or `up`).
STARTS = {
    "agent-offline": (),
    "agent-npm-publish": ("--egress", "npm", "--publish", AGENT_PUBLISH),
    "agent-report": ("--egress", "report"),
    "pi-web-offline": (),
    "pi-web-filtered-publish": ("--egress", "npm", "--publish", UI_PUBLISH),
    "judge-up": (),
    "judge-offline": ("--features", "judge"),
}
# The services whose containers each start adds.
SERVICES = {
    "up": {"llama", "llama-forward"},
    "agent-offline": {"agent-pi", "session-proxy"},
    "agent-npm-publish": {"agent-pi", "session-proxy", "port-forward"},
    "agent-report": {"agent-pi", "session-proxy"},
    "pi-web-offline": {"agent-ui", "ui-forward"},
    "pi-web-filtered-publish": {"agent-ui", "ui-forward", "session-proxy", "port-forward"},
    "judge-up": {"judge", "judge-forward"},
    "judge-offline": {"agent-pi", "session-proxy"},
}
START_TIMEOUT = 1800
# An agent check container can live for 0.2 s only: poll without a pause
# worth mentioning, and start again when a poll still missed it.
POLL = 0.02
ATTEMPTS = 3
# Inspect keys that change between two runs of one tree, at any depth;
# matched case-insensitively.
VOLATILE = {
    key.lower()
    for key in (
        "Id",
        "Created",
        "State",
        "Image",
        "ImageDigest",
        "Pod",
        "Dependencies",
        "ExecIDs",
        "RestartCount",
        "SizeRw",
        "SizeRootFs",
        "LogPath",
        "ConmonPidFile",
        "PidFile",
        "OCIConfigPath",
        "StaticDir",
        "Rootfs",
        "GraphDriver",
        "ResolvConfPath",
        "HostnamePath",
        "HostsPath",
        "Hostname",
        "SandboxID",
        "SandboxKey",
        "EndpointID",
        "NetworkID",
        "MacAddress",
        "mac_address",
        "IPAddress",
        "IPPrefixLen",
        "Gateway",
        "IPv6Gateway",
        "GlobalIPv6Address",
        "GlobalIPv6PrefixLen",
        "LinkLocalIPv6Address",
        "LinkLocalIPv6PrefixLen",
        "lockNumber",
        "ExitCommand",
        "network_interface",
        "containers",
        "Containers",
        "ContainerIDFile",
    )
}
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
KEEP_ADDRESSES = {"127.0.0.1", "0.0.0.0"}
# Also inside a cgroup path (`user-libpod_pod_<id>.slice`).
LONG_ID_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")
SHORT_ID_RE = re.compile(r"^[0-9a-f]{12}$")
# A start's random name part (tokencrate.agents: tokencrate-agent-<hex>,
# tokencrate-agent-check-<hex>, with their proxy, forwarder, network, and
# log), the agent check's scratch directory (mkdtemp), and a project's
# home or log directory name (agenthome.agent_home_name).
RANDOM_NAME_RE = re.compile(r"(agent-(?:check-)?)[0-9a-f]{12}\b")
CHECK_SCRATCH_RE = re.compile(r"(tokencrate-agent-check-)[a-z0-9_]{8}(?![a-z0-9_])")
HOME_NAME_RE = re.compile(r"\b(project-)[0-9a-f]{12}\b")


def tokencrate_command(*arguments: str) -> list[str]:
    return ["bash", "bin/tokencrate", *arguments]


def host_addresses() -> list[str]:
    """The host's addresses other than loopback and IPv6 link-local: every
    interface address `ip` lists, and the source address of a route out,
    which needs no `ip`."""
    found: set[str] = set()
    if shutil.which("ip"):
        result = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, check=False)
        if result.returncode == 0 and result.stdout.strip():
            for interface in json.loads(result.stdout):
                found.update(item.get("local", "") for item in interface.get("addr_info") or [])
    for family, target in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                # A datagram socket's connect sends nothing; it picks the
                # source address of the route.
                probe.connect((target, 9))
                found.add(probe.getsockname()[0])
        except OSError:
            pass
    usable = []
    for text in found:
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            continue
        if not (address.is_loopback or address.is_link_local or address.is_unspecified):
            usable.append(text)
    return sorted(usable)


def connects(address: str, port: int, timeout: float = 2) -> bool:
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return True
    except OSError:
        return False


def memory_bytes(text: str) -> int:
    """A Compose `mem_limit` (`8g`, `512m`, a byte count) in bytes."""
    match = re.fullmatch(r"(\d+)([bkmg]?)", text.strip().lower())
    if not match:
        raise SystemExit(f"LLM_AGENT_MEMORY_LIMIT={text!r} is no size this check reads")
    return int(match[1]) * {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match[2]]


def process_caps(pid: int) -> dict[str, str]:
    """The effective and bounding capabilities of a host process; empty when
    it is gone. An exec into the container would need it to outlive the
    engine's own start of the exec."""
    try:
        lines = Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    return {line.split(":")[0]: line.split()[-1] for line in lines if line.startswith(("CapEff", "CapBnd"))}


class Seen:
    """What the polls of one start saw: the containers' inspect documents,
    their networks', and the capabilities of each container's process 1."""

    def __init__(self) -> None:
        self.documents: dict[str, dict] = {}
        self.networks: dict[str, dict] = {}
        self.caps: dict[str, dict[str, str]] = {}
        self.checked: set[str] = set()


class Contract:
    def __init__(self, arguments: argparse.Namespace) -> None:
        os.environ.pop("HF_TOKEN", None)
        self.settings = env.load(ROOT)
        self.engine = engines.detect(self.settings, launching=False)
        self.project = self.settings.project_name
        self.features: str | None = arguments.features
        self.verdict = Verdict()
        self.snapshot: dict[str, dict] = {}
        # The features of the start being checked (None: LLM_FEATURES).
        self.selection: str | None = self.features
        self.probed: set[tuple[str, int]] = set()
        self.addresses = host_addresses()
        self.agents_dir = ROOT / self.settings.agents_dir
        self.memory = memory_bytes(self.settings.get("LLM_AGENT_MEMORY_LIMIT"))
        self.model_pids = int(self.settings.get("LLM_PIDS_LIMIT"))
        self.user = f"{os.getuid()}:{os.getgid()}"
        if self.inspect(f"tokencrate-ui-{UI}") is not None:
            raise SystemExit(f"a {UI} UI is running; stop it first: bash bin/tokencrate ui stop {UI}")
        self.scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="tokencrate-contract-")))
        self.projects: list[Path] = []
        # The environment wins over .env for every wrapper command.
        roots = [entry for entry in self.settings.get("LLM_PROJECT_ROOTS").split(":") if entry]
        os.environ["LLM_PROJECT_ROOTS"] = ":".join([*roots, str(self.scratch)])
        print(f"engine {self.engine.name}, host addresses {', '.join(self.addresses) or 'none'}", flush=True)

    # --- Engine ---------------------------------------------------------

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

    def inspect_all(self, names: list[str], kind: str = "container") -> list[dict]:
        """The documents of those that exist, in one engine call."""
        if not names:
            return []
        result = self.engine_run(kind, "inspect", *names)
        return json.loads(result.stdout) if result.stdout.strip() else []

    def inspect(self, name: str, kind: str = "container") -> dict | None:
        documents = self.inspect_all([name], kind)
        return documents[0] if documents else None

    def project_ids(self, kind: str = "container") -> list[str]:
        if kind == "network":
            listing = ["network", "ls", "--quiet"]
        else:
            listing = ["ps", "--all", "--quiet"]
        result = self.engine_run(*listing, "--filter", f"label={PROJECT_LABEL}={self.project}")
        return result.stdout.split()

    def tokencrate(self, *arguments: str, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        print(f"$ bash bin/tokencrate {' '.join(arguments)}", flush=True)
        result = subprocess.run(
            tokencrate_command(*arguments),
            cwd=ROOT,
            env={**os.environ, **(extra or {})},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=START_TIMEOUT,
            check=False,
        )
        print(textwrap.indent(result.stdout, "    "), end="", flush=True)
        return result

    # --- Starts ---------------------------------------------------------

    def poll(self, start: str, seen: Seen, before: set[str]) -> None:
        """Inspect the containers added since `before` and the networks they
        are on; a running one replaces what an earlier poll saw. What a
        short-lived container shows is read of all of them before the
        checks, which take longer."""
        for document in self.inspect_all([cid for cid in self.project_ids() if cid not in before]):
            name = document["Name"].lstrip("/")
            state = document.get("State") or {}
            running = state.get("Running", False)
            if running and name not in seen.caps and (caps := process_caps(state.get("Pid") or 0)):
                seen.caps[name] = caps
            if running or name not in seen.documents:
                seen.documents[name] = document
        for name, document in seen.documents.items():
            for network in (document.get("NetworkSettings") or {}).get("Networks") or {}:
                if network not in seen.networks and (found := self.inspect(network, "network")) is not None:
                    seen.networks[network] = found
            if name in seen.caps and name not in seen.checked:
                seen.checked.add(name)
                self.check(start, document, seen.caps[name])

    def unread(self, start: str, seen: Seen) -> set[str]:
        """The services of a start that no poll read while they ran."""
        return SERVICES[start] - {self.service(seen.documents[name]) for name in seen.checked}

    def finish(self, start: str, seen: Seen) -> None:
        services = {self.service(document) for document in seen.documents.values()}
        self.verdict.expect(
            SERVICES[start] <= services, f"{start}: containers of {sorted(SERVICES[start])} ran ({sorted(services)})"
        )
        unread = sorted(set(seen.documents) - seen.checked)
        self.verdict.expect(not unread, f"{start}: each container was read while it ran (not read: {unread})")
        self.record(start, seen.documents, seen.networks)

    def during(self, start: str, arguments: list[str], extra: dict[str, str] | None = None) -> None:
        """Run a start that ends by itself (`smoke --agent`, `up`) and
        inspect each container it adds while it runs; again when a
        container ended before a poll read it."""
        for attempt in range(1, ATTEMPTS + 1):
            before = set(self.project_ids())
            seen = Seen()
            print(f"\n== {start} ==\n$ bash bin/tokencrate {' '.join(arguments)}", flush=True)
            output = self.scratch / f"{start}.log"
            with output.open("w", encoding="utf-8") as sink:
                process = subprocess.Popen(
                    tokencrate_command(*arguments),
                    cwd=ROOT,
                    env={**os.environ, **(extra or {})},
                    stdin=subprocess.DEVNULL,
                    stdout=sink,
                    stderr=subprocess.STDOUT,
                )
                deadline = time.monotonic() + START_TIMEOUT
                while process.poll() is None and time.monotonic() < deadline:
                    self.poll(start, seen, before)
                    time.sleep(POLL)
                if process.poll() is None:
                    process.kill()
                process.wait()
            # A detached start (`up`) leaves its containers running.
            self.poll(start, seen, before)
            print(textwrap.indent(output.read_text(encoding="utf-8", errors="replace"), "    "), end="", flush=True)
            self.verdict.expect(process.returncode == 0, f"{start}: the start exits 0 ({process.returncode})")
            unread = self.unread(start, seen)
            if process.returncode != 0 or not unread or attempt == ATTEMPTS:
                break
            print(f"{start}: no poll read {sorted(unread)} while it ran; starting again", flush=True)
        self.finish(start, seen)

    def ui(self, start: str, *egress: str) -> None:
        """Start pi-web, inspect what it added, and stop it."""
        project = self.scratch / start
        project.mkdir()
        self.projects.append(project)
        before = set(self.project_ids())
        print(f"\n== {start} ==", flush=True)
        started = self.tokencrate("ui", UI, *egress, "--port", UI_PORTS[start], "--dir", str(project), *self.options())
        self.verdict.expect(started.returncode == 0, f"{start}: the start exits 0 ({started.returncode})")
        seen = Seen()
        self.poll(start, seen, before)
        self.finish(start, seen)
        stopped = self.tokencrate("ui", "stop", UI)
        self.verdict.expect(stopped.returncode == 0, f"{start}: ui stop exits 0 ({stopped.returncode})")

    def running_stack(self) -> None:
        print("\n== up ==", flush=True)
        seen = Seen()
        self.poll("up", seen, set())
        if self.unread("up", seen):
            raise SystemExit("run `bash bin/tokencrate up` first")
        self.finish("up", seen)

    def down(self) -> None:
        print("\n== down ==", flush=True)
        result = self.tokencrate("down")
        self.verdict.expect(result.returncode == 0, f"down exits 0 ({result.returncode})")
        containers = self.project_ids()
        networks = self.project_ids("network")
        self.verdict.expect(not containers, f"no container of project {self.project} is left ({len(containers)})")
        self.verdict.expect(not networks, f"no network of project {self.project} is left ({len(networks)})")

    def options(self) -> list[str]:
        return ["--features", self.features] if self.features is not None else []

    # --- Contract -------------------------------------------------------

    @staticmethod
    def service(document: dict) -> str:
        return ((document.get("Config") or {}).get("Labels") or {}).get(SERVICE_LABEL, "")

    def agent_pids(self) -> int:
        """The agent services' pids_limit for the current start's selection."""
        return features.pids_limit(session.selected_features(self.settings, self.selection))

    def check(self, start: str, document: dict, caps: dict[str, str]) -> None:
        name = document["Name"].lstrip("/")
        service = self.service(document)
        host = document.get("HostConfig") or {}
        config = document.get("Config") or {}
        label = f"{start}: {name} ({service})"
        expect = self.verdict.expect
        expect(host.get("ReadonlyRootfs") is True, f"{label}: read-only root")
        expect(host.get("Init") is True, f"{label}: init process")
        dropped = host.get("CapDrop") or []
        # Docker reports the `ALL` it was given; Podman the capabilities
        # it dropped, with none left effective or bounding.
        no_caps = "ALL" in dropped or (not document.get("EffectiveCaps") and not document.get("BoundingCaps"))
        expect(not host.get("CapAdd") and no_caps, f"{label}: no capability ({dropped})")
        options = host.get("SecurityOpt") or []
        expect(
            any(o.startswith("no-new-privileges") and not o.endswith(":false") for o in options),
            f"{label}: no-new-privileges ({options})",
        )
        expect(config.get("User") == self.user, f"{label}: user {self.user} ({config.get('User')})")
        memory = self.memory if service in AGENT_SERVICES else 0
        expect(host.get("Memory") == memory, f"{label}: memory limit {memory} ({host.get('Memory')})")
        if service in AGENT_SERVICES:
            pids = self.agent_pids()
        elif service in ("llama", "judge"):
            pids = self.model_pids
        else:
            pids = FIXED_PIDS.get(service)
        expect(
            pids is not None and host.get("PidsLimit") == pids, f"{label}: pids limit {pids} ({host.get('PidsLimit')})"
        )
        expect(
            set(caps.values()) == {"0000000000000000"},
            f"{label}: process 1 has no effective or bounding capability ({caps})",
        )
        if service in NO_FORWARDING:
            # These run as long as the session or the stack; an engine can
            # list one as running a moment before it accepts an exec.
            for _ in range(10):
                forwarding = self.engine_run("exec", name, "cat", "/proc/sys/net/ipv4/ip_forward")
                if forwarding.returncode == 0:
                    break
                time.sleep(0.5)
            shown = forwarding.stdout.strip() or " ".join(forwarding.stderr.split())[:200]
            expect(shown == "0", f"{label}: ip_forward 0 ({shown})")
        self.check_ports(label, document)

    def check_ports(self, label: str, document: dict) -> None:
        expect = self.verdict.expect
        # What the start asked for and what the engine bound.
        bindings = [
            (f"{table} {key}", bound)
            for table, source in (
                ("PortBindings", (document.get("HostConfig") or {}).get("PortBindings") or {}),
                ("Ports", (document.get("NetworkSettings") or {}).get("Ports") or {}),
            )
            for key, bound_list in source.items()
            for bound in bound_list or []
        ]
        for where, bound in bindings:
            expect(bound.get("HostIp") == "127.0.0.1", f"{label}: {where} on 127.0.0.1 ({bound})")
        for port in sorted({int(bound["HostPort"]) for _, bound in bindings if bound.get("HostPort")}):
            if (label, port) in self.probed:
                continue
            self.probed.add((label, port))
            deadline = time.monotonic() + 15
            while not (reached := connects("127.0.0.1", port)) and time.monotonic() < deadline:
                time.sleep(0.5)
            expect(reached, f"{label}: the host connects to 127.0.0.1:{port}")
            expect(bool(self.addresses), f"{label}: the host has another address to probe port {port} on")
            for address in self.addresses:
                expect(not connects(address, port), f"{label}: no connection to {address} port {port}")

    # --- Snapshot -------------------------------------------------------

    def replacements(self) -> list[tuple[str, str]]:
        pairs = [(str(self.scratch), "<scratch>"), (str(ROOT), "<root>"), (str(Path.home()), "<home>")]
        for project in self.projects:
            pairs.append((agenthome.agent_home_name(project), f"{project.name}-<home>"))
        return sorted(pairs, key=lambda pair: -len(pair[0]))

    def normal_text(self, text: str) -> str:
        for old, new in self.replacements():
            text = text.replace(old, new)
        text = LONG_ID_RE.sub("<id>", text)
        text = RANDOM_NAME_RE.sub(r"\1<hex>", text)
        text = CHECK_SCRATCH_RE.sub(r"\1<tmp>", text)
        text = HOME_NAME_RE.sub(r"\1<hex>", text)
        if text.startswith(f"{WRAPPER_LABEL}="):
            return f"{WRAPPER_LABEL}=<pid>"
        return IPV4_RE.sub(lambda match: match[0] if match[0] in KEEP_ADDRESSES else "<ipv4>", text)

    def normal(self, value, key: str = ""):
        if isinstance(value, dict):
            result = {}
            for name, item in value.items():
                if name.lower() in VOLATILE:
                    continue
                if name == WRAPPER_LABEL:
                    item = "<pid>"
                result[self.normal_text(name)] = self.normal(item, name)
            return result
        if isinstance(value, list):
            items = [self.normal(item, key) for item in value]
            if key in ("Aliases", "DNSNames"):
                # The engines add the container's short ID.
                items = [item for item in value if not SHORT_ID_RE.match(str(item))]
                items = [self.normal(item, key) for item in items]
            if key == "Env":
                items = sorted(item for item in items if not str(item).startswith("HOSTNAME="))
            if key in ("Mounts", "Binds"):
                items = sorted(items, key=lambda item: json.dumps(item, sort_keys=True))
            return items
        if isinstance(value, str):
            return self.normal_text(value)
        return value

    def record(self, start: str, documents: dict[str, dict], networks: dict[str, dict]) -> None:
        self.snapshot[start] = {
            "containers": {self.normal_text(name): self.normal(document) for name, document in documents.items()},
            "networks": {self.normal_text(name): self.normal(document) for name, document in networks.items()},
        }

    def cleanup(self) -> None:
        if self.inspect(f"tokencrate-ui-{UI}") is not None:
            self.tokencrate("ui", "stop", UI)
        for project in self.projects:
            shutil.rmtree(self.agents_dir / "egress" / agenthome.agent_home_name(project), ignore_errors=True)
            for agent in agenthome.AGENTS:
                shutil.rmtree(session.agent_home_directory(self.settings, agent, project), ignore_errors=True)
        shutil.rmtree(self.scratch, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n\n")[0])
    parser.add_argument("--features", default=None, help="every start's features (default: LLM_FEATURES)")
    parser.add_argument("--judge", action="store_true", help="also start the judge service and check it")
    parser.add_argument("--down", action="store_true", help="end with down and check nothing is left")
    parser.add_argument("--snapshot", default="", help="write the normalised inspect snapshot here")
    parser.add_argument("--only", default="", help="comma-separated starts after up: " + ", ".join(STARTS))
    arguments = parser.parse_args()
    only = [item for item in arguments.only.split(",") if item]
    if unknown := sorted(set(only) - set(STARTS)):
        parser.error(f"unknown starts: {', '.join(unknown)}")
    chosen = [start for start in STARTS if start in (only or STARTS)]
    if not arguments.judge:
        chosen = [start for start in chosen if not start.startswith("judge-")]
    run = Contract(arguments)
    try:
        run.running_stack()
        for start in chosen:
            if start.startswith("agent-"):
                run.during(start, ["smoke", "--agent", "pi", *STARTS[start], *run.options()])
            elif start.startswith("pi-web-"):
                run.ui(start, *STARTS[start])
            elif start == "judge-up":
                os.environ["LLM_JUDGE_SERVER"] = "true"
                run.during(start, ["up"])
            else:
                run.selection = "judge"
                run.during(start, ["smoke", "--agent", "pi", *STARTS[start]])
        if arguments.down:
            run.down()
    finally:
        run.cleanup()
    if arguments.snapshot:
        document = {"engine": run.engine.name, "starts": run.snapshot}
        Path(arguments.snapshot).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"snapshot: {arguments.snapshot}", flush=True)
    status, reason = run.verdict.result("every container is hardened and publishes on 127.0.0.1 alone")
    print(f"\n== summary ({run.engine.name}) ==\n{status} {reason}", flush=True)
    return 1 if run.verdict.failed else 0


if __name__ == "__main__":
    sys.exit(main())
