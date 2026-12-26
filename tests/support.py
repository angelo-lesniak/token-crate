"""Shared helpers for the package tests: a scratch checkout, a controlled
environment, and the fake engine on PATH."""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[1]
ENGINE_BIN = SOURCE_ROOT / "tests" / "fixtures" / "engine-bin"
COPIED = (
    "bin",
    "tokencrate",
    "config",
    "services",
    "compose.yaml",
    "compose",
    "pins.env",
    ".env.example",
)
# The package the way `-m tokencrate` runs it, on a scratch host with 64 GiB
# of system memory, 60 GiB of it available, whatever the machine running the
# tests has: doctor reads /proc/meminfo itself, so no fake on PATH answers
# for it the way tests/fixtures/engine-bin/nvidia-smi does for the GPU.
SCRATCH_HOST = """\
import sys
from unittest import mock
from tokencrate import cli, doctor
memory = {"MemTotal": 64 * 1048576, "MemAvailable": 60 * 1048576}
with mock.patch.object(doctor, "_meminfo_kb", memory.get):
    sys.exit(cli.main(sys.argv[1:]))
"""
# What the scratch host runs from PATH besides the fake engines: the shim's
# bash and dirname, python3, which also runs the fake engines, and the git
# and uname that skills fetch and doctor run.
SCRATCH_TOOLS = ("bash", "dirname", "git", "python3", "uname")
# Where compose.yaml mounts the agent home; the contract test and the
# integration checks read the container against it.
HOME_IN_CONTAINER = "/home/agent"


def home_tmpfs_directories(agent: str) -> set[str]:
    """Every ancestor of a retained bind needs a writable, owned tmpfs of
    its own (the home root among them, as "."); the engines otherwise
    create root-owned ancestors for nested mounts. What the tests check
    compose.yaml and a running container against."""
    from tokencrate.agenthome import PERSISTENT_DIRECTORIES

    return {str(parent) for relative in PERSISTENT_DIRECTORIES[agent] for parent in Path(relative).parents}


def tool_path(directory: Path, *tools: str) -> str:
    """`directory` as a PATH entry, holding a link to each of `tools`: python3
    is the interpreter running the tests, any other tool the program this
    process's PATH finds. A test that narrows PATH names what it runs this
    way, never through /usr/bin or /bin, where a CI runner need not have it
    (tests/test_project_contracts.py checks)."""
    directory.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        target = sys.executable if tool == "python3" else shutil.which(tool)
        if target is None:
            raise AssertionError(f"{tool} is not on PATH; the test runs it")
        link = directory / tool
        if not link.is_symlink():
            link.symlink_to(target)
    return str(directory)


def shipped(kind: str) -> list[str]:
    """The names of the shipped entries under config/<kind> (one TOML file
    each), in name order, which is the order the package reads them."""
    return sorted(path.stem for path in (SOURCE_ROOT / "config" / kind).glob("*.toml"))


def _reserved_ports() -> Iterator[int]:
    """The ports of blocks that this process holds until it ends, each once.

    A port the kernel picked and the test then closed is any other
    program's again: the kernel gives it to the next bind to port 0, and to
    the next outgoing connection, before the test's server listens on it.
    So the ports lie outside the range the kernel picks from, and a socket
    bound to a loopback address nothing else uses keeps test processes that
    run at the same time out of each other's blocks."""
    size = 64
    low, high = map(int, Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split())
    blocks = range(10000, 65536 - size, size)
    # A host whose range covers every port has no such block.
    outside = [first for first in blocks if first + size <= low or first > high] or list(blocks)
    with contextlib.ExitStack() as holders:
        for first in random.sample(outside, len(outside)):
            try:
                holders.enter_context(socket.socket()).bind(("127.0.0.254", first))
            except OSError:
                continue
            # Not the first: a server on every address meets the holder.
            for port in range(first + 1, first + size):
                with socket.socket() as probe:
                    try:
                        # Every address: a listener on any of them blocks such a server.
                        probe.bind(("", port))
                    except OSError:
                        continue
                yield port
    raise AssertionError("no free block of ports")


# The process that reserved the ports, and the ports: a fork reserves its own.
_ports: tuple[int, Iterator[int]] | None = None


def free_port() -> int:
    """A port nothing listens on, and that nothing else takes while this
    process runs, so `up` and `status` see no service and a server started
    on it can listen."""
    global _ports
    if _ports is None or _ports[0] != os.getpid():
        _ports = (os.getpid(), _reserved_ports())
    return next(_ports[1])


class Scratch:
    """A temporary copy of the repository with its own home, storage, and
    project directories, so no test touches the real checkout or $HOME."""

    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tokencrate-test-"))
        self.root = self.tmp / "checkout"
        self.root.mkdir()
        for name in COPIED:
            source = SOURCE_ROOT / name
            if source.is_dir():
                shutil.copytree(source, self.root / name, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(source, self.root / name)
        self.home = self.tmp / "home"
        self.project = self.home / "src" / "project"
        self.project.mkdir(parents=True)
        self.storage = self.tmp / "storage"
        for name in ("weights", "agents", "skills", "local-skills"):
            (self.storage / name).mkdir(parents=True)
        self.port = str(free_port())
        self.ui_port = free_port()
        # A PATH with the tools and no container engine.
        self.tools = tool_path(self.tmp / "tools", *SCRATCH_TOOLS)

    @contextlib.contextmanager
    def ui_listener(self):
        """Something that answers on the UI port, the way the forwarder does
        once the UI container is up."""
        handler = type("Answer", (http.server.BaseHTTPRequestHandler,), {})
        handler.log_message = lambda *_args: None
        handler.do_GET = lambda self: (self.send_response(200), self.end_headers())
        server = http.server.HTTPServer(("127.0.0.1", self.ui_port), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield
        finally:
            server.shutdown()
            server.server_close()

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def environment(self, **overrides: str) -> dict[str, str]:
        env = {
            "PATH": f"{ENGINE_BIN}{os.pathsep}{self.tools}",
            "HOME": str(self.home),
            "PYTHONPATH": str(self.root),
            "PYTHONDONTWRITEBYTECODE": "1",
            "CONTAINER_ENGINE": "docker",
            "LLM_WEIGHTS_DIR": str(self.storage / "weights"),
            "LLM_AGENTS_DIR": str(self.storage / "agents"),
            "LLM_SKILLS_DIR": str(self.storage / "skills"),
            "LLM_LOCAL_SKILLS_DIR": str(self.storage / "local-skills"),
            "LLM_SKILL_SETS": "",
            "LLM_DEFAULT_PROFILE": "",
            "LLM_DEVICE": "nvidia",
            "LLM_PORT": self.port,
        }
        env.update(overrides)
        return {key: value for key, value in env.items() if value is not None}

    def run(self, *arguments: str, cwd: Path | None = None, **overrides: str) -> subprocess.CompletedProcess:
        """Run the package the way the shim does, on the scratch host, and
        capture both streams."""
        return subprocess.run(
            [sys.executable, "-c", SCRATCH_HOST, *arguments],
            cwd=cwd or self.root,
            env=self.environment(**overrides),
            capture_output=True,
            text=True,
            check=False,
        )

    def run_shim(self, *arguments: str, **overrides: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.root / "bin" / "tokencrate"), *arguments],
            cwd=self.project,
            env=self.environment(**overrides),
            capture_output=True,
            text=True,
            check=False,
        )

    def render_fixture(self, *profile_ids: str) -> None:
        """Pretend a render happened: an INI section and a pi model entry per profile."""
        path = self.root / "build" / "models.ini"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "[*]\njinja = true\n" + "".join(f"\n[{name}]\nmodel = /models/{name}.gguf\n" for name in profile_ids)
        )
        # The wrapper reads the loadable profiles and their slots back from
        # the pi model list, not from the INI.
        pi_list = self.root / "build" / "agents" / "pi" / "models.json"
        pi_list.parent.mkdir(parents=True, exist_ok=True)
        models = [{"id": name, "contextWindow": 32768} for name in profile_ids]
        pi_list.write_text(json.dumps({"providers": {"tokencrate": {"models": models}}}))
