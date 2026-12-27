#!/usr/bin/env python3
"""Runtime contract of every container, volume, and network the project
makes, on the engine bin/tokencrate selects.

It starts terminal sessions side by side (held open by pi's RPC mode), then
the pi-web UI, through the public CLI, beside the stack that `up` left:

    agent-npm-publish    agent pi --egress npm --publish <port>
    agent-offline        agent pi
    agent-report         agent pi --egress report
    agent-judge          agent pi --features judge (--judge)
    ui-offline           ui pi-web
    ui-npm-publish       ui pi-web --egress npm --publish <port>

and compares what the engine reports and what the kernel shows of each
container's first process (/proc) with the tables below:

- Hardening: a read-only root, an init process, no effective or bounding
  capability, no privilege gain, a seccomp filter, the host user, and the
  process limit; for a session its memory limit too, and a seccomp profile
  that refuses it a user namespace, which Podman's own does not.
- Isolation: no namespace of the host or of another container (Docker has
  one user namespace for all), and no device or further group except the
  model services' GPU.
- Network: none for llama, judge, sessions, and UIs, with no route, the
  shipped hosts file, and an empty resolv.conf; for the others the one
  network of their kind, ip_forward off, and no listener but their own (the
  proxy's on its loopback). Each published port is on 127.0.0.1 alone: the
  host connects to it there and on none of its other addresses. The model's
  port refuses a Host that does not name this machine, a foreign Origin, and
  a cross-site request.
- Mounts: exactly the socket volumes of the container's role, the listener's
  writable and every other read-only; exactly its host paths, each at its
  target, writable or not; and its tmpfs mounts with their options and size.
- The volumes are private tmpfs volumes, the names, labels, and owners are
  the declared ones, and nothing else carries the project's label. Docker's
  two bridges join no containers, and the publishers' has no way out.
- A session that replaces a published socket with a link gets the host to
  nothing the publisher does not mount.
- A second `up` keeps the containers. A volume under the project's name that
  TokenCrate did not make is refused and kept. A session leaves nothing when
  it ends, on a repeated Ctrl-C too, and the next start removes what a killed
  wrapper left.

`--judge` starts the judge service first and needs its weights
(nemotron-3.5-decision-8b-q4-k-m, or a stand-in file at its path); it runs
until `down`.
`--down` ends with `down` and checks that nothing of the project is left.

Run it after `up`, with no pi-web UI and no other session running, on each
engine (Docker Engine with CONTAINER_ENGINE=docker DOCKER_CONTEXT=default):

    python3 tests/engine_contract.py [--features names] [--judge] [--down]

Each container prints one line per expectation and the status is 1 when
one failed. It removes the UIs, the scratch projects, and their agent
homes it created. The module name keeps it out of the `test_*` discovery
of the static gate.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.live import Held, Live, Verdict, finish, name_of, role_of  # noqa: E402
from tests.support import free_port  # noqa: E402

UI = "pi-web"
# The network of each role; a session and a model service have none.
NETWORKS = {"model-publish": "publish", "publish": "publish", "ui-forward": "publish", "proxy": "out"}
DOCKER_BRIDGES = {
    "pub": {
        "com.docker.network.bridge.enable_icc": "false",
        "com.docker.network.bridge.enable_ip_masquerade": "false",
    },
    "out": {"com.docker.network.bridge.enable_icc": "false"},
}
HOSTS = ["127.0.0.1 localhost llama judge"]
NAMESPACES = ("cgroup", "ipc", "mnt", "net", "pid", "user", "uts")
AGENTS = ROOT / "services" / "agents"
# What /dev holds on both engines without a device passed in.
DEV = set("core fd full mqueue null ptmx pts random shm stderr stdin stdout tty urandom zero".split())
# The tmpfs mounts of a session beside its /tmp: target, size, mode, options.
SESSION_TMPFS = {
    ("/run/tokencrate", "64m", "1777", "nodev noexec nosuid"),
    ("/home/agent", "256m", "750", "nodev nosuid"),
    ("/home/agent/.pi", "256m", "750", "nodev nosuid"),
    ("/home/agent/.pi/agent", "256m", "750", "nodev nosuid"),
}
GREETING = "tokencrate-contract"
# A server of the project: it greets whoever sends something.
SERVER = """require("net").createServer((s) => {
  s.on("error", () => {});
  s.once("data", () => s.end(process.argv[2]));
}).listen(Number(process.argv[1]), "127.0.0.1")"""
# Prints `open` when a connection to <host> <port> succeeds.
CONNECT = """const s = require("net").connect({ host: process.argv[1], port: Number(process.argv[2]), timeout: 3000 });
for (const [event, text] of [["connect", "open"], ["timeout", "closed"], ["error", "closed"]])
  s.on(event, () => { console.log(text); process.exit(); });"""


@dataclass(frozen=True)
class Start:
    """One start and what its options give it."""

    label: str
    egress: str = ""
    port: int = 0
    judge: bool = False
    ui_port: int = 0

    @property
    def options(self) -> list[str]:
        return [
            *(("--egress", self.egress) if self.egress else ()),
            *(("--publish", str(self.port)) if self.port else ()),
            *(("--features", "judge") if self.judge else ()),
        ]

    @property
    def roles(self) -> set[str]:
        helpers = {"proxy": bool(self.egress), "publish": bool(self.port), "ui-forward": bool(self.ui_port)}
        return {"ui" if self.ui_port else "agent", *(role for role, needed in helpers.items() if needed)}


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


def connects(address: str, port: int, wait: float = 0) -> bool:
    """Whether the host connects, tried again for `wait` seconds."""
    deadline = time.monotonic() + wait
    while True:
        try:
            with socket.create_connection((address, port), timeout=2):
                return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)


def answer(port: int) -> bytes:
    """What a server behind a published port sends for a request."""
    received = b""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
            connection.sendall(b"GET /health HTTP/1.0\r\n\r\n")
            while chunk := connection.recv(4096):
                received += chunk
    except OSError:
        pass
    return received


def health(port: int, header: str, value: str) -> str:
    """The status of the model API's health check for this header, and whose
    refusal it is: llama-server refuses another site's Origin itself."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", "/health", headers={header: value})
        response = connection.getresponse()
        ours = response.read().startswith(b"TokenCrate: refused")
        return f"{response.status}{' by the port' if ours else ''}"
    finally:
        connection.close()


def memory_bytes(text: str) -> int:
    """A size (`8g`, `512m`, a byte count) in bytes."""
    match = re.fullmatch(r"(\d+)([bkmg]?)", text.strip().lower())
    if not match:
        raise SystemExit(f"{text!r} is no size this check reads")
    return int(match[1]) * {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match[2]]


class Kernel:
    """What /proc shows of a container's first process."""

    def __init__(self, pid: int) -> None:
        self.proc = Path(f"/proc/{pid}")

    def rows(self, name: str) -> list[list[str]]:
        return [line.split() for line in (self.proc / name).read_text(encoding="utf-8").splitlines()]

    def status(self, *keys: str) -> dict[str, str]:
        values = {row[0].rstrip(":"): row[-1] for row in self.rows("status") if row}
        return {key: values.get(key, "") for key in keys}

    def namespaces(self) -> set[str]:
        return {os.readlink(self.proc / "ns" / kind) for kind in NAMESPACES}

    def routed(self) -> set[str]:
        """The devices that have a route, without the loopback's own."""
        devices = {row[0] for row in self.rows("net/route")[1:]} | {row[-1] for row in self.rows("net/ipv6_route")}
        return devices - {"lo"}

    def listeners(self) -> set[str]:
        """The TCP listeners, without Docker's resolver on 127.0.0.11."""
        found = set()
        for row in self.rows("net/tcp")[1:] + self.rows("net/tcp6")[1:]:
            address, port = row[1].split(":")
            if row[3] == "0A":
                shown = str(ipaddress.ip_address(bytes.fromhex(address)[::-1])) if len(address) == 8 else address
                found.add(f"{shown}:{int(port, 16)}")
        return {listener for listener in found if not listener.startswith("127.0.0.11:")}

    def mounts(self) -> dict[str, tuple[set[str], str, set[str]]]:
        """The mount's options, the file system, and its options, by target."""
        found = {}
        for row in self.rows("mountinfo"):
            kind, _, options = row[row.index("-") + 1 :]
            found[row[4]] = (set(row[5].split(",")), kind, set(options.split(",")))
        return found


class Contract(Live):
    def __init__(self, arguments: argparse.Namespace) -> None:
        super().__init__("contract", arguments.features)
        self.verdict = Verdict()
        self.addresses = host_addresses()
        self.user = f"{os.getuid()}:{os.getgid()}"
        self.memory = memory_bytes(self.settings.get("LLM_AGENT_MEMORY_LIMIT"))
        self.sessions_dir = self.settings.build_dir / "sessions"
        self.pids = 4096 if "browser" in (self.features or self.settings.get("LLM_FEATURES")) else 512
        # By container name; then the names of what this run's starts made,
        # and the volumes' labels.
        self.starts: dict[str, Start] = {}
        self.seen: set[str] = set()
        self.volumes: dict[str, dict[str, str]] = {f"{self.project_name}-model": {}}
        if self.inspect(f"tokencrate-ui-{UI}") is not None:
            raise SystemExit(f"a {UI} UI is running; stop it first: bash bin/tokencrate ui stop {UI}")
        self.expect(bool(self.addresses), f"the host has another address to probe ({', '.join(self.addresses)})")

    def expect(self, condition: bool, text: str) -> bool:
        return self.verdict.expect(condition, text)

    # --- One container --------------------------------------------------

    def check(self, label: str, document: dict, start: Start | None = None, project: Path | None = None) -> None:
        """Compare one container with its role's place in the tables; `start`
        and `project` are its session's."""
        name, role = name_of(document), role_of(document)
        host, config = document["HostConfig"], document["Config"]
        kernel = Kernel(document["State"]["Pid"])
        self.seen.add(name)

        def expect(condition: bool, text: str) -> None:
            self.expect(condition, f"{label}: {role}: {text}")

        in_session, model_service = role in ("agent", "ui"), role in ("llama", "judge")
        # --- Hardening
        expect(host.get("ReadonlyRootfs") is True and "ro" in kernel.mounts()["/"][0], "read-only root")
        expect(host.get("Init") is True, "init process")
        expect(not host.get("CapAdd"), "no capability added")
        none = "0" * 16
        wanted = {"CapEff": none, "CapBnd": none, "NoNewPrivs": "1", "Seccomp": "2"}
        wanted |= {"Uid": str(os.getuid()), "Gid": str(os.getgid())}
        status = kernel.status(*wanted)
        expect(status == wanted, f"process 1: the user, no capability or privilege gain, a seccomp filter ({status})")
        if in_session:
            refused = self.engine_run("exec", name, "unshare", "-U", "true").stderr.strip()
            expect("not permitted" in refused, f"the shipped seccomp profile refuses a user namespace ({refused})")
        expect(config.get("User") == self.user, f"user {self.user} ({config.get('User')})")
        memory = self.memory if in_session else 0
        expect(host.get("Memory") == memory, f"memory limit {memory} ({host.get('Memory')})")
        if in_session:
            pids = 512 if start.judge else self.pids
        else:
            pids = int(self.settings.get("LLM_PIDS_LIMIT")) if model_service else 64
        expect(host.get("PidsLimit") == pids, f"pids limit {pids} ({host.get('PidsLimit')})")
        # --- Isolation
        shared = kernel.namespaces() & Kernel(os.getpid()).namespaces()
        kinds = {link.partition(":")[0] for link in shared}
        expect(kinds == ({"user"} if self.engine.name == "docker" else set()), f"no namespace of the host ({kinds})")
        modes = {key: host.get(key) or "" for key in ("CgroupnsMode", "IpcMode", "PidMode", "UsernsMode", "UTSMode")}
        expect(set(modes.values()) <= {"", "private", "shareable"}, f"nor of another container ({modes})")
        if not model_service:
            # Rootless Podman names no device in its document.
            present = set(self.engine_run("exec", name, "ls", "/dev").stdout.split())
            devices = [*(host.get("Devices") or []), *(host.get("DeviceRequests") or []), *sorted(present ^ DEV)]
            expect(not devices, f"no device ({devices})")
            (groups,) = (row[1:] for row in kernel.rows("status") if row[0] == "Groups:")
            expect(groups == [str(os.getgid())], f"no further group ({groups})")
        self.check_network(expect, role, name, document, kernel, start)
        self.check_mounts(expect, role, name, document, kernel, project)

    def check_network(self, expect, role: str, name: str, document: dict, kernel: Kernel, start: Start | None) -> None:
        kind = NETWORKS.get(role, "none")
        docker = f"{self.project_name}_{'pub' if kind == 'publish' else 'out'}"
        network = kind if kind == "none" else "pasta" if self.engine.name == "podman" else docker
        mode = document["HostConfig"].get("NetworkMode")
        expect(mode == network, f"network {network} ({mode})")
        if self.engine.name == "docker":
            joined = sorted((document.get("NetworkSettings") or {}).get("Networks") or {})
            expect(joined == [network], f"no other network ({joined})")
        if kind == "none":
            expect(not kernel.routed(), f"no route ({', '.join(kernel.routed())})")
            files = [
                [line for line in self.engine_run("exec", name, "cat", path).stdout.splitlines() if line]
                for path in ("/etc/hosts", "/etc/resolv.conf")
            ]
            expect(files == [HOSTS, []], f"the shipped hosts and resolv.conf ({files})")
            if role in ("llama", "judge"):
                healthy = self.engine_run("exec", name, "curl", "-sf", "http://localhost:8080/health")
                expect(healthy.returncode == 0, f"healthy on localhost ({healthy.stdout.strip()})")
        else:
            forwarding = self.engine_run("exec", name, "cat", "/proc/sys/net/ipv4/ip_forward").stdout.strip()
            expect(forwarding == "0", f"ip_forward 0 ({forwarding})")
            own = {"proxy": "127.0.0.1:3128", "publish": f"0.0.0.0:{start.port if start else 0}"}
            listeners = kernel.listeners()
            expect(listeners == {own.get(role, "0.0.0.0:8080")}, f"its own listener alone ({sorted(listeners)})")
        # What the start asked for and what the engine bound.
        bound = [
            item
            for table in (document["HostConfig"].get("PortBindings"), document["NetworkSettings"].get("Ports"))
            for items in (table or {}).values()
            for item in items or []
        ]
        expect({item.get("HostIp") for item in bound} <= {"127.0.0.1"}, f"ports on 127.0.0.1 alone ({bound})")
        ports = {int(item["HostPort"]) for item in bound if item.get("HostPort")}
        published = {
            "model-publish": {int(self.settings.port)},
            "publish": {start.port if start else 0},
            "ui-forward": {start.ui_port if start else 0},
        }
        expect(ports == published.get(role, set()), f"publishes {sorted(ports) or 'no port'}")
        for port in ports:
            expect(connects("127.0.0.1", port, wait=15), f"the host connects to 127.0.0.1:{port}")
            for address in self.addresses:
                expect(not connects(address, port), f"no connection to {address} port {port}")
            if role == "model-publish":
                for key, value, wanted in (
                    ("Host", "localhost:1", "200"),
                    ("Host", "evil.example", "403 by the port"),
                    ("Origin", "http://evil.example", "403 by the port"),
                    ("Sec-Fetch-Site", "cross-site", "403 by the port"),
                ):
                    status = health(port, key, value)
                    expect(status == wanted, f"{key}: {value} gets {wanted} ({status})")

    def check_mounts(self, expect, role: str, name: str, document: dict, kernel: Kernel, project: Path | None) -> None:
        owner = document["Config"]["Labels"].get("io.tokencrate.session", "")
        mounted = kernel.mounts()
        volumes, binds = set(), set()
        for mount in document.get("Mounts") or []:
            options, kind, own = mounted[mount["Destination"]]
            if ("rw" in options) is not mount["RW"]:
                expect(False, f"{mount['Destination']} is mounted as the engine reports it ({options})")
            if mount["Type"] == "volume":
                volumes.add((mount["Destination"], mount["Name"], mount["RW"]))
                tight = {"nosuid", "nodev", "noexec"} <= options and {"size=1024k", "mode=700"} <= own
                expect(kind == "tmpfs" and tight, f"{mount['Destination']} is a private tmpfs ({kind}, {sorted(own)})")
            else:
                binds.add((mount["Destination"], mount["Source"], mount["RW"]))
        wanted = self.sockets(role, owner, self.starts.get(name))
        expect(volumes == wanted, f"mounts the socket volumes of its role alone ({sorted(volumes)})")
        wanted = {(target, str(source), rw) for target, source, rw in self.host_paths(role, owner, project)}
        expect(binds == wanted, f"mounts its {len(wanted)} host paths alone ({sorted(binds ^ wanted)})")
        wanted = {(target, memory_bytes(size), mode, options) for target, size, mode, options in self.tmpfs(role)}
        found = set()
        for target in document["HostConfig"].get("Tmpfs") or {}:
            options, _, own = mounted[target]
            given = dict(option.partition("=")[::2] for option in own)
            limits = " ".join(sorted(options & {"nodev", "noexec", "nosuid"}))
            # The kernel shows no mode for 1777, its default.
            found.add((target, memory_bytes(given.get("size", "0")), given.get("mode", "1777"), limits))
        expect(found == wanted, f"its {len(wanted)} tmpfs mounts, options, and sizes ({sorted(found ^ wanted)})")

    def tmpfs(self, role: str) -> set[tuple[str, str, str, str]]:
        """The tmpfs mounts of a role: target, size, mode, options."""
        if role in ("agent", "ui"):
            return {("/tmp", self.settings.get("LLM_AGENT_TMPFS_SIZE"), "1777", "nodev nosuid"), *SESSION_TMPFS}
        size = self.settings.get("LLM_TMPFS_SIZE") if role in ("llama", "judge") else "16m"
        return {("/tmp", size, "1777", "nodev noexec nosuid")}

    def host_paths(self, role: str, owner: str, project: Path | None) -> set[tuple[str, Path | None, bool]]:
        """The host's files and directories in a role: target, source, writable."""
        etc, build = "/etc/tokencrate", self.settings.build_dir
        home = self.agent_homes(project)[0] if project else Path()
        names = {("/etc/hosts", AGENTS / "hosts", False), ("/etc/resolv.conf", AGENTS / "resolv.conf", False)}
        models = {("/models", self.settings.weights_dir, False), *names}
        shim = (f"{etc}/shim.js", AGENTS / "shim.js", False)
        forwarder = {(f"{etc}/http-forward.js", AGENTS / "http-forward.js", False)}
        agent = {
            (str(project), project, True),
            ("/home/agent/.pi/agent/sessions", home / ".pi/agent/sessions", True),
            (f"{etc}/agent", ROOT / "config/agents/pi", False),
            (f"{etc}/agent-generated/models.json", build / "agents/pi/models.json", False),
            ("/opt/tokencrate/skills", self.settings.skills_dir, False),
            ("/opt/tokencrate/skills-local", self.settings.local_skills_dir, False),
            shim,
            *names,
        }
        metrics = {("/var/lib/tokencrate/metrics", self.settings.metrics_dir, True)}
        return {
            "llama": {
                (f"{etc}/models.ini", build / "models.ini", False),
                (f"{etc}/chat-templates", ROOT / "config/chat-templates", False),
                (f"{etc}/ui-config.json", ROOT / "config/llama/ui-config.json", False),
                *models,
                *(metrics if self.settings.dashboard else ()),
            },
            "judge": models,
            "agent": agent,
            "ui": {("/home/agent/.pi-web", home / ".pi-web", True), *agent},
            "proxy": {
                (f"{etc}/egress", ROOT / "services/egress", False),
                (f"{etc}/egress-session", self.sessions_dir / owner, False),
                ("/var/log/tokencrate/egress.jsonl", self.egress_logs(project or Path()) / f"{owner}.jsonl", True),
                shim,
            },
            "publish": {shim},
            "model-publish": forwarder,
            "ui-forward": forwarder,
        }[role]

    def sockets(self, role: str, owner: str, start: Start | None) -> set[tuple[str, str, bool]]:
        """The socket volumes of a role: target, name, writable."""
        own = {directory: f"{self.project_name}-{owner}-{directory}" for directory in ("proxy", "in")}
        shared = {directory: f"{self.project_name}-{directory}" for directory in ("model", "judge")}
        if start:
            wanted = {
                "model": False,
                **({"judge": False} if start.judge else {}),
                **({"proxy": False} if start.egress else {}),
                **({"in": True} if start.port or start.ui_port else {}),
            }
        else:
            wanted = {
                "llama": {"model": True},
                "judge": {"judge": True},
                "model-publish": {"model": False},
                "proxy": {"proxy": True},
                "publish": {"in": False},
                "ui-forward": {"in": False},
            }[role]
        return {(f"/run/tc/{directory}", (own | shared)[directory], rw) for directory, rw in wanted.items()}

    # --- The starts -----------------------------------------------------

    def stack(self, *roles: str) -> dict[str, str]:
        """Check the containers of `up`; their IDs by role."""
        found = {role_of(item): item for item in self.containers()}
        if set(found) != set(roles):
            raise SystemExit(f"the project has containers of {sorted(found)}, not of {sorted(roles)}; run `up` first")
        for role, item in found.items():
            names = {"model-publish": f"{self.project_name}-llama-publish"}
            self.expect(name_of(item) == names.get(role, f"{self.project_name}-{role}"), f"{role} is {name_of(item)}")
            self.check("up", item)
        return {role: item["Id"] for role, item in found.items()}

    def check_session(self, start: Start, owner: str, container: str, project: Path, pid: int = 0) -> None:
        """Check the containers and volumes of one session, found by its label."""
        self.starts[container] = start
        found = self.containers(session=owner)
        roles = sorted(role_of(item) for item in found)
        self.expect(roles == sorted(start.roles), f"{start.label}: containers of {sorted(start.roles)} run ({roles})")
        names = {
            "proxy": f"tokencrate-proxy-{owner}",
            "publish": f"tokencrate-publish-{owner}",
            "ui-forward": f"tokencrate-ui-forward-{UI}",
        }
        for item in found:
            role, labels = role_of(item), item["Config"]["Labels"]
            wrapper = labels.get("io.tokencrate.wrapper", "")
            self.expect(
                name_of(item) == names.get(role, container)
                and labels.get("io.tokencrate.ui", "") == (UI if start.ui_port else "")
                and re.fullmatch(rf"{pid or '[0-9]+'}:.+", wrapper) is not None,
                f"{start.label}: {role}: the name and labels of its session ({name_of(item)}, {wrapper})",
            )
            self.check(start.label, item, start, project)
        for directory in [*(["proxy"] if start.egress else []), *(["in"] if start.port or start.ui_port else [])]:
            self.volumes[f"{self.project_name}-{owner}-{directory}"] = {"io.tokencrate.session": owner}

    def terminals(self, starts: list[Start]) -> dict[str, Held]:
        """The terminal sessions, all at once; the first alone, since it
        builds the images of the others."""
        first, *others = starts
        held = {first.label: self.begin(first).ready()}
        held |= {start.label: self.begin(start) for start in others}
        for start in starts:
            terminal = held[start.label].ready()
            project = self.project(start.label)
            self.check_session(start, terminal.id, terminal.container, project, terminal.process.pid)
        return held

    def begin(self, start: Start) -> Held:
        chosen, self.features = self.features, None if start.judge else self.features
        try:
            return self.hold(start.label, *start.options)
        finally:
            self.features = chosen

    def ui(self, start: Start) -> bool:
        started = self.tokencrate(
            *("ui", UI, *start.options, "--port", str(start.ui_port)),
            *("--dir", str(self.project(start.label)), *self.options()),
        )
        return started.returncode == 0

    # --- Volumes and networks -------------------------------------------

    def check_volumes(self) -> None:
        found = {item["Name"]: item for item in self.inspect_all("volume", self.listed("volume"))}
        self.seen |= set(found)
        self.expect(set(found) == set(self.volumes), f"the project has these volumes alone: {', '.join(sorted(found))}")
        uid, gid = (0, 0) if self.engine.name == "podman" else (os.getuid(), os.getgid())
        wanted = {f"uid={uid}", f"gid={gid}", "mode=0700", "size=1m", "nosuid", "nodev", "noexec"}
        for name, item in found.items():
            options, labels = item.get("Options") or {}, item.get("Labels") or {}
            declared = (options.get("type"), options.get("device")) == ("tmpfs", "tmpfs")
            declared = declared and set(options.get("o", "").split(",")) == wanted
            self.expect(declared, f"the volume {name} has the declared options ({options})")
            self.expect(self.volumes.get(name, {}).items() <= labels.items(), f"the volume {name} names its session")

    def check_networks(self, proxy: str, publisher: str) -> None:
        """Podman gives each container a stack of its own. Docker's bridges
        are read, and tried from the two containers on them."""
        found = {item["Name"]: item for item in self.inspect_all("network", self.listed("network"))}
        docker = self.engine.name == "docker"
        wanted = {f"{self.project_name}_{kind}": options for kind, options in DOCKER_BRIDGES.items()} if docker else {}
        self.expect(set(found) == set(wanted), f"the project has these networks alone: {', '.join(found) or 'none'}")
        for name, options in wanted.items():
            present = found.get(name, {}).get("Options") or {}
            self.expect(options.items() <= present.items(), f"the network {name} has the declared options ({present})")
        if not docker:
            return
        address = {}
        for name in (proxy, f"{self.project_name}-llama-publish"):
            networks = self.inspect(name)["NetworkSettings"]["Networks"]
            (address[name],) = (network["IPAddress"] for network in networks.values())
        model = address[f"{self.project_name}-llama-publish"]

        def reached(container: str, host: str, port: int) -> bool:
            result = self.engine_run("exec", container, "node", "-e", CONNECT, host, str(port))
            if result.returncode or not result.stdout.strip():
                raise RuntimeError(f"the probe in {container} did not run: {result.stderr.strip()}")
            return result.stdout.strip() == "open"

        self.expect(connects(model, 8080), f"the model's publisher listens on its bridge ({model}:8080)")
        self.expect(not reached(publisher, model, 8080), "another publisher does not reach it there")
        self.expect(reached(proxy, "1.1.1.1", 443), "a proxy reaches the internet")
        self.expect(not reached(publisher, "1.1.1.1", 443), "a publisher does not")
        self.expect(not connects(address[proxy], 3128), f"the host does not reach the proxy ({address[proxy]}:3128)")

    # --- What a session may try, and how it ends --------------------------

    def planted_links(self, held: Held, port: int) -> None:
        """The session owns `in`; its publisher follows a link there in its
        own file system, which holds that directory alone."""
        path = f"/run/tc/in/{port}.sock"
        self.engine_run("exec", "--detach", held.container, "node", "-e", SERVER, str(port), GREETING)
        connects("127.0.0.1", port, wait=5)
        deadline = time.monotonic() + 10
        while (received := answer(port)) != GREETING.encode() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.expect(received == GREETING.encode(), f"a published server answers the host ({received})")
        for target in (
            "/run/tc/model/llama.sock",
            "/run/tc/proxy/proxy.sock",
            "/proc/1/root/run/tc/model/llama.sock",
        ):
            script = '[[ -S "$1.own" ]] || mv "$1" "$1.own"; ln -sfn "$2" "$1" && readlink "$1"'
            planted = self.shell(held.container, script, path, target).stdout.strip()
            received = answer(port)
            self.expect(planted == target and not received, f"a link to {target} answers nothing ({received[:60]})")
        self.shell(held.container, 'mv -T "$1.own" "$1"', path)
        received = answer(port)
        self.expect(received == GREETING.encode(), f"the published server answers again ({received})")

    def leftovers(self, when: str, stack: dict[str, str]) -> None:
        """Nothing but the stack exists."""
        containers = {role_of(item): item["Id"] for item in self.containers()}
        self.expect(containers == stack, f"{when}: the stack's containers alone, unchanged ({sorted(containers)})")
        shared = {f"{self.project_name}-{name}" for name in ("model", *(["judge"] if "judge" in stack else []))}
        volumes = set(self.listed("volume"))
        self.expect(volumes == shared, f"{when}: the stack's volumes alone ({sorted(volumes)})")
        directories = [path.name for path in self.sessions_dir.glob("*")]
        self.expect(not directories, f"{when}: no session directory or key copy ({directories})")

    def endings(self, stack: dict[str, str]) -> None:
        killed = self.hold("killed", "--egress", "npm", "--publish", str(free_port())).ready()
        os.kill(killed.process.pid, signal.SIGKILL)
        killed.close()
        deadline = time.monotonic() + 30
        while self.containers(session=killed.id, role="agent") and time.monotonic() < deadline:
            time.sleep(0.2)
        left = sorted(role_of(item) for item in self.containers(session=killed.id))
        self.expect(left == ["proxy", "publish"], f"a killed wrapper leaves its helpers ({left})")
        interrupted = self.hold("interrupted", "--egress", "npm", "--publish", str(free_port())).ready()
        left = [*self.listed("container", session=killed.id), *self.listed("volume", session=killed.id)]
        self.expect(not left, f"the next start removes them ({left})")
        while interrupted.process.poll() is None:
            interrupted.interrupt()
            time.sleep(0.7)
        # A last Ctrl-C can come after the removal, while Python exits, and
        # end it by the signal: 130 in a shell all the same.
        status = interrupted.close()
        ended = status in (130, -signal.SIGINT)
        self.expect(ended, f"a session that gets Ctrl-C until it ends exits 130 ({status})")
        self.leftovers("after Ctrl-C", stack)

    def planted_volume(self, name: str, *arguments: str) -> None:
        """A start refuses a volume under its name that TokenCrate did not
        make, starts nothing, and leaves the volume: it may hold a user's data."""
        before = set(self.listed("container"))
        self.engine_run("volume", "create", name)
        try:
            refused = self.tokencrate(*arguments)
            refusal = f"the volume {name} was not made by TokenCrate" in refused.stdout
            self.expect(refused.returncode != 0 and refusal, f"{arguments[0]} refuses the planted volume {name}")
            self.expect(set(self.listed("container")) <= before, f"{arguments[0]} started nothing beside it")
            self.expect(self.inspect(name, "volume") is not None, f"{name} is kept")
        finally:
            self.engine_run("volume", "rm", name)

    def down(self) -> None:
        result = self.tokencrate("down")
        self.expect(result.returncode == 0, f"down exits 0 ({result.returncode})")
        for kind in ("container", "volume", "network"):
            field = "{{.Names}}" if kind == "container" else "{{.Name}}"
            flags = ["--all"] if kind == "container" else []
            names = self.engine_run(kind, "ls", *flags, "--format", field).stdout.split()
            ours = (f"{self.project_name}-", f"{self.project_name}_")
            left = [name for name in names if name.startswith(ours) or name in self.seen] + self.listed(kind)
            self.expect(not left, f"no {kind} of the project is left ({left})")
        self.expect(not (self.settings.build_dir / "stack.json").exists(), "no stack record is left")

    # --- The run --------------------------------------------------------

    def run(self, judge: bool) -> None:
        print("\n== the stack ==", flush=True)
        stack = self.stack("llama", "model-publish")
        if judge:
            os.environ["LLM_JUDGE_SERVER"] = "true"
            self.volumes[f"{self.project_name}-judge"] = {}
        again = self.tokencrate("up")
        self.expect(again.returncode == 0, f"a second up exits 0 ({again.returncode})")
        kept = {role_of(item): item["Id"] for item in self.containers()}
        self.expect(stack.items() <= kept.items(), "a second up keeps the containers")
        if judge:
            stack = self.stack("llama", "model-publish", "judge")

        print("\n== the terminal sessions ==", flush=True)
        npm = Start("agent-npm-publish", egress="npm", port=free_port())
        starts = [npm, Start("agent-offline"), Start("agent-report", egress="report")]
        held = self.terminals([*starts, *([Start("agent-judge", judge=True)] if judge else [])])

        print("\n== the UI ==", flush=True)
        for start in (
            Start("ui-offline", ui_port=free_port()),
            Start("ui-npm-publish", egress="npm", port=free_port(), ui_port=free_port()),
        ):
            if self.expect(self.ui(start), f"{start.label}: the start exits 0"):
                self.check_session(start, f"ui-{UI}", f"tokencrate-ui-{UI}", self.project(start.label))

        print("\n== the volumes and networks ==", flush=True)
        self.check_volumes()
        self.check_networks(held[npm.label].proxy, f"tokencrate-ui-forward-{UI}")
        self.planted_links(held[npm.label], npm.port)

        print("\n== the ends ==", flush=True)
        for label, terminal in held.items():
            status = terminal.close()
            self.expect(status == 0, f"{label}: the session exits with pi's status 0 ({status})")
        self.expect(self.tokencrate("ui", "stop", UI).returncode == 0, "ui stop exits 0")
        self.leftovers("after every session", stack)
        self.endings(stack)
        project = str(self.project("planted"))
        planted = ("ui", UI, "--port", str(free_port()), "--dir", project, *self.options())
        self.planted_volume(f"{self.project_name}-ui-{UI}-in", *planted)

    def cleanup(self) -> None:
        self.stop_uis(UI)
        super().cleanup()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n\n")[0])
    parser.add_argument("--features", default=None, help="every start's features (default: LLM_FEATURES)")
    parser.add_argument("--judge", action="store_true", help="start the judge service too, and a session with it")
    parser.add_argument("--down", action="store_true", help="end with down and check that nothing is left")
    arguments = parser.parse_args()
    contract = Contract(arguments)
    try:
        contract.run(arguments.judge)
        if arguments.down:
            print("\n== down ==", flush=True)
            contract.down()
            contract.planted_volume(f"{contract.project_name}-model", "up")
    finally:
        contract.cleanup()
    return finish(contract, contract.verdict, "every container, volume, and network is as declared")


if __name__ == "__main__":
    sys.exit(main())
