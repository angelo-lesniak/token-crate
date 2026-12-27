"""The container engine: detection, and the containers, volumes, and
networks of this project on it.

Podman is selected before Docker; `CONTAINER_ENGINE` fixes the choice. Podman
must be rootless and run crun (the keep-id mapping relies on it).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import TokenCrateError, warn
from .containers import (
    PROJECT_LABEL,
    ROLE_LABEL,
    SPEC_LABEL,
    Container,
    Host,
    Volume,
    network_name,
    run_arguments,
    spec_digest,
    volume_arguments,
    volume_options,
)
from .env import Settings
from .files import write_atomic

ENGINES = ("podman", "docker")
# The first Docker whose ports on 127.0.0.1 no other machine reaches
# (`exposed_ports`).
DOCKER_LOOPBACK_MAJOR = 28
# Docker's bridges, by `Container.network`. No container reaches another on
# its bridge; a publisher's packets keep their private source address, so
# none of them finds a way back from outside the host.
DOCKER_BRIDGES = {
    "publish": {
        "com.docker.network.bridge.enable_icc": "false",
        "com.docker.network.bridge.enable_ip_masquerade": "false",
    },
    "out": {"com.docker.network.bridge.enable_icc": "false"},
}


def publishes(container: dict, port: str) -> bool:
    ports = (container.get("NetworkSettings") or {}).get("Ports") or {}
    return any(
        bound.get("HostIp") == "127.0.0.1" and str(bound.get("HostPort")) == port
        for bindings in ports.values()
        for bound in bindings or []
    )


def label(document: dict, name: str) -> str:
    """A label of a container or volume as `inspect` reports it."""
    return ((document.get("Config") or document).get("Labels") or {}).get(name, "")


def name_of(container: dict) -> str:
    return str(container.get("Name") or "").lstrip("/")


def state_of(container: dict) -> str:
    return str((container.get("State") or {}).get("Status") or "unknown")


def missing_only(errors: str | None) -> bool:
    """Whether every line of a failed command on several containers,
    volumes, or networks says that one of them does not exist."""
    lines = [line.lower() for line in (errors or "").splitlines() if line.strip()]
    gone = ("no such ", "no container with", "not found")
    return bool(lines) and all(any(text in line for text in gone) for line in lines)


def _run(command: list[str], env: dict[str, str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, env=env, check=False, **kwargs)


def cause_of(result: subprocess.CompletedProcess) -> str:
    """What a failed command said; its status when it said nothing."""
    return (result.stderr or "").strip() or f"exit status {result.returncode}"


def run_tool(command: list[str], env: dict[str, str]) -> tuple[str | None, str]:
    """(stdout, cause): the stdout of a host tool and an empty cause, or None
    and the first line of what went wrong when the tool is missing, cannot
    be started, or fails."""
    if shutil.which(command[0], path=env.get("PATH")) is None:
        return None, f"{command[0]} was not found"
    try:
        result = _run(command, env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as error:
        return None, str(error)
    if result.returncode == 0:
        return result.stdout, ""
    return None, cause_of(result).partition("\n")[0]


def tool_output(command: list[str], env: dict[str, str]) -> str | None:
    """stdout of a host tool, or None when it did not succeed."""
    return run_tool(command, env)[0]


def podman_rootless_crun(env: dict[str, str]) -> tuple[str, str]:
    """(rootless, runtime) as Podman reports them, or empty strings."""
    output = tool_output(["podman", "info", "--format", "{{.Host.Security.Rootless}}/{{.Host.OCIRuntime.Name}}"], env)
    if not output or "/" not in output:
        return "", ""
    rootless, _, runtime = output.strip().partition("/")
    return rootless, runtime


def docker_version(env: dict[str, str]) -> str:
    """The version of Docker's daemon, or an empty string; `docker --version`
    names the client's."""
    return (tool_output(["docker", "version", "--format", "{{.Server.Version}}"], env) or "").strip()


def major_version(version: str) -> int | None:
    major = version.partition(".")[0]
    return int(major) if re.fullmatch(r"[0-9]+", major) else None


def exposed_ports(version: str) -> str:
    """Why this Docker Engine must publish no port; empty when it may. From
    28 on, Docker drops what other machines send to a port published on
    127.0.0.1; a version that cannot be read may be older."""
    major = major_version(version)
    if major is not None and major >= DOCKER_LOOPBACK_MAJOR:
        return ""
    return (
        f"Docker Engine {DOCKER_LOOPBACK_MAJOR} or newer is required to publish a port (found: "
        f"{version or 'unknown'}): an older one lets machines on the same network segment reach the ports it "
        "publishes on 127.0.0.1; update Docker"
    )


@dataclass
class EngineFacts:
    """What the probes reported for one engine candidate; `doctor` prints
    them one finding each, `detect` accepts or refuses on them."""

    name: str
    present: bool = False
    version_line: str = ""
    reachable: bool = False
    # The first line of what the engine said when it was not reachable.
    error: str = ""
    # `docker_version`, where it was asked: `doctor` does, `detect` does not.
    server_version: str | None = None
    rootless: str = ""
    runtime: str = ""

    @property
    def usable(self) -> bool:
        """Reachable; Podman also rootless with crun."""
        return self.reachable and (self.name != "podman" or (self.rootless, self.runtime) == ("true", "crun"))


def inspect_engine(name: str, env: dict[str, str]) -> EngineFacts:
    """Run the probes for one engine, stopping at the first missing piece."""
    facts = EngineFacts(name=name)
    facts.present = shutil.which(name, path=env.get("PATH")) is not None
    if not facts.present:
        return facts
    facts.version_line = (tool_output([name, "--version"], env) or "").strip() or f"{name} is installed"
    info, facts.error = run_tool([name, "info"], env)
    facts.reachable = info is not None
    if not facts.reachable:
        return facts
    if name == "podman":
        facts.rootless, facts.runtime = podman_rootless_crun(env)
    return facts


@dataclass
class Engine:
    name: str
    settings: Settings
    # Docker's, once something asked for it (`docker_version`).
    server_version: str | None = None
    # Whether Ctrl-C came during an `uninterrupted` block.
    interrupted: bool = field(default=False, init=False)
    _apart: bool = field(default=False, init=False)

    @property
    def env(self) -> dict[str, str]:
        return self.settings.environ

    @property
    def host(self) -> Host:
        return Host(self.name, self.settings.project_name, os.getuid(), os.getgid())

    def command(self, *args: str, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
        """Run an engine command (`podman ...` or `docker ...`)."""
        result = _run(
            [self.name, *args],
            self.env,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            text=True,
            start_new_session=self._apart,
        )
        if check and result.returncode:
            raise TokenCrateError(f"{self.name} {args[0]} failed" + (f": {cause_of(result)}" if capture else ""))
        return result

    @contextlib.contextmanager
    def uninterrupted(self) -> Iterator[None]:
        """No signal cuts the block short. A Ctrl-C is noted in
        `interrupted` for the caller; a hang-up or termination takes effect
        after the block, or none under nohup. The block's engine commands run in a session of
        their own, where the terminal's signals do not reach them: a Podman
        command handles SIGINT even when it is started with the signal
        ignored, and ends halfway."""
        held: list[int] = []

        def note(*_) -> None:
            self.interrupted = True

        before = {signal.SIGINT: signal.signal(signal.SIGINT, note)}
        for signum in (signal.SIGHUP, signal.SIGTERM):
            before[signum] = signal.signal(signum, lambda each, _frame: held.append(each))
        self._apart = True
        try:
            yield
        except TokenCrateError as error:
            if held:
                warn(str(error))  # the signal ends the command without it
            raise
        finally:
            self._apart = False
            for signum, handler in before.items():
                signal.signal(signum, handler)
            if held:
                signal.raise_signal(held[0])

    @property
    def lock_file(self) -> Path:
        # One lock per project, whichever engine runs its stack (the stack
        # record below says which); the name is validated, so it is a safe
        # file name.
        return self.settings.build_dir / "locks" / f"{self.settings.project_name}.lock"

    @contextlib.contextmanager
    def lock(self, command: str = ""):
        """Serialize the steps that change this checkout's stack: creating
        its containers, volumes, and networks, and removing what another
        command may be creating. A build, a wait, a session in the
        foreground, and its own end run without it. The holder writes its PID
        and `command` into the lock file, so a second command can say whom
        it waits for before it blocks."""
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(self.lock_file, os.O_RDWR | os.O_CREAT, 0o644), "r+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pid, _, held_by = handle.read().strip().partition(" ")
                holder = (
                    f"`{held_by}` (pid {pid})" if held_by else f"pid {pid}" if pid else "another tokencrate command"
                )
                warn(f"waiting for {holder} to finish")
                fcntl.flock(handle, fcntl.LOCK_EX)
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()} {command}".rstrip() + "\n")
            handle.flush()
            yield

    @property
    def stack_record(self) -> Path:
        return stack_record_path(self.settings)

    def record_stack(self) -> None:
        """Remember which engine runs this project's stack, for every later
        command (`detect` reads it until `down` removes it)."""
        write_atomic(self.stack_record, json.dumps({"engine": self.name, "project": self.settings.project_name}) + "\n")

    def forget_stack(self) -> None:
        self.stack_record.unlink(missing_ok=True)

    # --- Containers --------------------------------------------------------

    def _listed(self, kind: str, *flags: str, only: str, owner: str) -> list[str]:
        filters = [f"{owner or PROJECT_LABEL}={self.settings.project_name}", *([only] if only else [])]
        wanted = [argument for value in filters for argument in ("--filter", f"label={value}")]
        return self.command(kind, "ls", *flags, "--quiet", *wanted, capture=True).stdout.split()

    def _inspect(self, kind: str, names: list[str]) -> list[dict]:
        """The documents of those that still exist: a session's may go
        between a listing and this call."""
        if not names:
            return []
        result = self.command(kind, "inspect", "--format", "{{json .}}", *names, capture=True, check=False)
        if result.returncode and not missing_only(result.stderr):
            raise TokenCrateError(f"{self.name} {kind} inspect failed: {cause_of(result)}")
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]

    def containers(self, *, all_states: bool = True, only: str = "", owner: str = "") -> list[dict]:
        """This project's containers as `inspect` reports them; with `only`
        (`<label>=<value>`) those that carry that label too. `owner` is the
        label that names the project, PROJECT_LABEL unless given."""
        flags = ("--all",) if all_states else ()
        return self._inspect("container", self._listed("container", *flags, only=only, owner=owner))

    def container(self, role: str) -> dict | None:
        """The one container of a model service or its publisher, in any state."""
        return next(iter(self.containers(only=f"{ROLE_LABEL}={role}")), None)

    def running(self, role: str) -> dict | None:
        """The container of a model service that runs."""
        found = self.container(role)
        return found if found and state_of(found) == "running" else None

    def container_state(self, name: str) -> str:
        """The state of a container, by name or ID; `removed` when the
        engine does not know it."""
        found = self._inspect("container", [name])
        return state_of(found[0]) if found else "removed"

    def foreign_container(self, name: str) -> bool:
        """Whether a container of this name exists that belongs to no
        project of this name (by its label); false for a name the engine
        does not know."""
        found = self._inspect("container", [name])
        return bool(found) and not self._owns(found[0])

    def _require_loopback_ports(self) -> None:
        """Refuse a Docker whose published ports other machines reach."""
        if self.name != "docker":
            return
        if self.server_version is None:
            self.server_version = docker_version(self.env)
        if problem := exposed_ports(self.server_version):
            raise TokenCrateError(problem)

    def require_port(self, name: str, port: str) -> None:
        """Refuse a port that `start` could not publish. An occupied one is
        accepted only when the named container publishes it; an empty name
        accepts none."""
        self._require_loopback_ports()
        for item in self.containers(all_states=False):
            if publishes(item, port):
                if name and name_of(item) == name:
                    return
                raise TokenCrateError(f"host port {port} belongs to the container {name_of(item)}; choose another port")
        if cause := loopback_bind_error(port):
            advice = "choose a higher one" if cause.endswith(UNPRIVILEGED_HINT) else "choose another port"
            raise TokenCrateError(f"cannot use host port {port}: {cause}; {advice}")

    def pull(self, image: str) -> None:
        """Fetch a pinned upstream image unless the engine has it. A start
        would do so too, but silently and under the stack lock."""
        if self.command("image", "inspect", image, capture=True, check=False).returncode:
            self.command("pull", image)

    def start(self, container: Container, image_id: str = "") -> None:
        """Run the container in the background, on Docker with its bridge.
        The caller holds the stack lock."""
        if container.ports:
            self._require_loopback_ports()
        self._require_volumes(container)
        if self.name == "docker" and container.network != "none":
            self._ensure_bridge(container.network)
        self.command(*run_arguments(self.host, container, image_id, detach=True), capture=True)

    def ensure(self, container: Container) -> None:
        """Keep the container when it runs from these arguments and the
        image that now has its name; start it anew otherwise. An upstream
        image is named by its digest, and may not be pulled yet."""
        image_id = ""
        if container.built:
            inspected = self.command("image", "inspect", "--format", "{{.Id}}", container.image, capture=True)
            image_id = inspected.stdout.strip()
        digest = spec_digest(self.host, container, image_id)
        found = self.containers(only=f"{ROLE_LABEL}={container.role}")
        if any(state_of(item) == "running" and label(item, SPEC_LABEL) == digest for item in found):
            return
        self.remove_containers(item["Id"] for item in found)
        self.start(container, image_id)

    def attach(self, container: Container, *, tty: bool = False) -> int:
        """Run the container in the foreground, removed when it ends, and
        return its status. It gets a terminal only with `tty`; a terminal
        on stdin that is not the caller's to give (a job under `timeout`, a
        background job) is replaced by /dev/null, because the engine would
        read it and stop the job with SIGTTIN. A pipe on stdin reaches the
        container. When this process is interrupted, the container is
        stopped before the exception goes on."""
        self._require_volumes(container)
        arguments = run_arguments(self.host, container, "", remove=True, tty=tty, stdin=True)
        stdin = subprocess.DEVNULL if not tty and sys.stdin.isatty() else None
        client = subprocess.Popen([self.name, *arguments], env=self.env, stdin=stdin)
        try:
            return client.wait()
        except BaseException:
            with self.uninterrupted():
                self._stop_client(client, container.name)
            raise

    def _stop_client(self, client: subprocess.Popen, name: str) -> None:
        """Stop the container a `run` client waits for. The client may still
        be creating it, so the stop is tried until the client is gone."""
        deadline = time.monotonic() + 15
        while client.poll() is None and time.monotonic() < deadline:
            self.command("stop", "-t", "5", name, capture=True, check=False)
            with contextlib.suppress(subprocess.TimeoutExpired):
                client.wait(timeout=0.5)
        client.kill()
        client.wait()

    def remove_containers(self, names: Iterable[str]) -> None:
        """Stop and remove containers by ID or name, in order. A process
        gets its stop signal, so that a proxy still logs the tunnels it
        closes."""
        for name in names:
            for action in ("stop", "rm"):
                deadline = time.monotonic() + 30
                while True:
                    result = self.command(action, name, capture=True, check=False)
                    # Stopping a run --rm container also removes it. Docker
                    # may still be removing it when stop returns, so the
                    # `rm` is retried until that removal is done.
                    if not result.returncode or missing_only(result.stderr):
                        break
                    detail = cause_of(result)
                    removing = "removal of container " in detail and "is already in progress" in detail
                    if not removing or time.monotonic() >= deadline:
                        raise TokenCrateError(f"{self.name} {action} failed: {detail}")
                    time.sleep(0.1)

    # --- Volumes and networks ----------------------------------------------

    def volumes(self) -> list[dict]:
        """This project's volumes as `inspect` reports them."""
        return self._inspect("volume", self._listed("volume", only="", owner=""))

    def remove_all(self, kind: str, *, only: str = "", owner: str = "") -> None:
        """Remove this project's volumes or networks, chosen as `containers`
        chooses. The engine refuses one that a container uses."""
        names = self._listed(kind, only=only, owner=owner)
        if names:
            result = self.command(kind, "rm", *names, capture=True, check=False)
            if result.returncode and not missing_only(result.stderr):
                raise TokenCrateError(f"{self.name} {kind} rm failed: {cause_of(result)}")

    def _require_volumes(self, container: Container) -> None:
        """A `run` creates a missing volume as a plain directory on disk,
        where no server listens; a `down` in another terminal may just have
        removed the model's."""
        names = {mount.source for mount in container.mounts if mount.volume}
        ours = {item["Name"] for item in self._inspect("volume", sorted(names)) if self._owns(item)}
        if missing := sorted(names - ours):
            remedy = "run: bash bin/tokencrate up" if self.settings.model_server else "start the session again"
            raise TokenCrateError(f"the volume {missing[0]} is gone; {remedy}")

    def _owns(self, document: dict) -> bool:
        return label(document, PROJECT_LABEL) == self.settings.project_name

    def ensure_volume(self, volume: Volume) -> None:
        self._ensure(
            "volume",
            volume.name,
            volume_options(self.host),
            dict(volume.labels),
            volume_arguments(self.host, volume),
        )

    def _ensure_bridge(self, network: str) -> None:
        name, options = network_name(self.host, network), DOCKER_BRIDGES[network]
        arguments = [argument for key, value in options.items() for argument in ("--opt", f"{key}={value}")]
        project = f"{PROJECT_LABEL}={self.settings.project_name}"
        self._ensure("network", name, options, {}, ["network", "create", "--label", project, *arguments, name])

    def _ensure(self, kind: str, name: str, options: dict[str, str], labels: dict[str, str], create: list[str]) -> None:
        """Create a volume or network unless it exists as declared. An
        engine keeps an existing one with the options it has, and `run`
        creates a missing volume as a plain directory on disk, so one with
        other options is replaced. One without this project's label may
        hold a user's data and is refused."""
        found = self._inspect(kind, [name])
        if found:
            if not self._owns(found[0]):
                raise TokenCrateError(
                    f"the {kind} {name} was not made by TokenCrate; "
                    f"remove it ({self.name} {kind} rm {name}) or set another COMPOSE_PROJECT_NAME"
                )
            present = found[0].get("Options") or {}
            if options.items() <= present.items() and labels.items() <= (found[0].get("Labels") or {}).items():
                return
            result = self.command(kind, "rm", name, capture=True, check=False)
            if result.returncode:
                raise TokenCrateError(
                    f"the {kind} {name} has other options than this start needs, and could not be replaced: "
                    f"{cause_of(result)}; run: bash bin/tokencrate down"
                )
        self.command(*create, capture=True)


# A refused bind keeps its cause: a security module can refuse one too.
UNPRIVILEGED_HINT = "as for a port below net.ipv4.ip_unprivileged_port_start"


def loopback_bind_error(port: str) -> str:
    """Bind the loopback port the way a publish will, and say what prevents
    it: an empty string when the port is free. `doctor` reports on it and
    `require_port` refuses on it, so the two cannot disagree; a listener on
    another address only does not block a loopback publish."""
    with socket.socket() as listener:
        # A recently closed connection in TIME_WAIT must not prevent restart.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", int(port)))
        except PermissionError as error:
            return f"{error}, {UNPRIVILEGED_HINT}"
        except OSError as error:
            return str(error)
    return ""


def stack_record_path(settings: Settings) -> Path:
    return settings.build_dir / "stack.json"


def recorded_engine(settings: Settings) -> str:
    """The engine `up` recorded for this project's stack, or an empty
    string when no stack record exists (or it belongs to another project)."""
    path = stack_record_path(settings)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as error:
        raise TokenCrateError(
            f"cannot read the record of the running containers {path}: {error}; remove it if no container is running"
        ) from error
    if not isinstance(record, dict) or record.get("project") != settings.project_name:
        return ""
    return str(record.get("engine") or "")


def requested_engine(settings: Settings) -> str:
    """The engine to probe: CONTAINER_ENGINE, or the one the running
    stack was started with when nothing is set; a setting that disagrees
    with the record is refused, because the other engine's stack would
    keep the GPU and the ports."""
    requested = settings.get("CONTAINER_ENGINE")
    recorded = recorded_engine(settings)
    if recorded and requested and requested != recorded:
        raise TokenCrateError(stack_runs_on(recorded, requested))
    return requested or recorded


def stack_runs_on(recorded: str, requested: str) -> str:
    return (
        f"the containers run on {recorded}, not {requested} (build/stack.json); "
        f"run: CONTAINER_ENGINE={recorded} bash bin/tokencrate down"
    )


# The wording of the engine gate, shared so that `detect`, which refuses,
# and `doctor`, which reports, cannot drift apart. `detect` adds the
# pointer to `doctor`; `doctor` is already the report.
NO_USABLE_ENGINE = "neither a rootless Podman with crun nor Docker is reachable"
RUN_DOCTOR = "run: bash bin/tokencrate doctor"


def unsupported_engine(name: str) -> str:
    return f"unsupported CONTAINER_ENGINE={name}"


@dataclass(frozen=True)
class Selection:
    """Which engine CONTAINER_ENGINE and the probes point at: the chosen
    facts, which are unusable when a named engine cannot run; the engines
    that are present but unusable, when nothing was named; and a name this
    project does not support. `detect` refuses on these and `doctor`
    reports them, from the one wording above."""

    chosen: EngineFacts | None = None
    candidates: tuple[EngineFacts, ...] = ()
    unsupported: str = ""


def select(env: dict[str, str], requested: str) -> Selection:
    """The requested engine wins and must be usable; otherwise the first
    usable of ENGINES, in order."""
    if requested:
        if requested not in ENGINES:
            return Selection(unsupported=requested)
        return Selection(chosen=inspect_engine(requested, env))
    present: list[EngineFacts] = []
    for candidate in ENGINES:
        facts = inspect_engine(candidate, env)
        if facts.usable:
            return Selection(chosen=facts)
        if facts.present:
            present.append(facts)
    return Selection(candidates=tuple(present))


def detect(settings: Settings, *, selection: Selection | None = None) -> Engine:
    """The engine every command uses; `selection` is what `doctor.gather`
    already probed, so `up` probes once. The stack record decides when
    CONTAINER_ENGINE is unset and refuses a setting that disagrees."""
    recorded = recorded_engine(settings)
    if selection is None:
        selection = select(settings.environ, requested_engine(settings))
    if selection.unsupported:
        raise TokenCrateError(unsupported_engine(selection.unsupported))
    facts = selection.chosen
    if facts is None:
        raise TokenCrateError(f"{NO_USABLE_ENGINE}; {RUN_DOCTOR}")
    if recorded and facts.name != recorded:
        raise TokenCrateError(stack_runs_on(recorded, facts.name))
    if not facts.usable:
        raise TokenCrateError(f"{facts.name} needs a reachable engine (Podman: rootless with crun); {RUN_DOCTOR}")
    return Engine(facts.name, settings, facts.server_version)
