"""The container engine: detection, Compose invocation, container lookup.

Podman is selected before Docker; `CONTAINER_ENGINE` fixes the choice. Podman
must be rootless and run crun (the keep-id mapping relies on it), and its
Compose provider must keep CDI device requests when a model service runs on
`nvidia` (the Docker Compose plugin drops them).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import TokenCrateError, devices, warn
from .env import Settings
from .files import write_atomic

ENGINES = ("podman", "docker")
# Both Docker Compose and podman-compose apply these labels.
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
# On a session network (`Engine.create_network`): the wrapper process that
# created it (`process_mark`), so `stale.sweep` leaves its start alone.
WRAPPER_LABEL = "io.tokencrate.wrapper"


def process_mark(pid: int) -> str:
    """`<pid>:<start time>` of a running process (its start in clock ticks
    after boot, /proc/<pid>/stat), which no later process with a reused
    PID shares; empty for a process that is gone, a zombie included."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return ""
    return f"{pid}:{fields[19]}" if len(fields) > 19 and fields[0] != "Z" else ""


def process_alive(mark: str) -> bool:
    """Whether the process a `process_mark` names still runs."""
    pid = mark.partition(":")[0]
    return pid.isdigit() and process_mark(int(pid)) == mark


def publishes(container: dict, port: str) -> bool:
    ports = (container.get("NetworkSettings") or {}).get("Ports") or {}
    return any(
        bound.get("HostIp") == "127.0.0.1" and str(bound.get("HostPort")) == port
        for bindings in ports.values()
        for bound in bindings or []
    )


def addresses(container: dict) -> dict[str, str]:
    """A listed container's (`Engine.containers`) IPv4 address on each
    network it is attached to, by the network's engine name; one container
    by ID on one network is `Engine.network_address`."""
    networks = (container.get("NetworkSettings") or {}).get("Networks") or {}
    return {network: str(value["IPAddress"]) for network, value in networks.items() if (value or {}).get("IPAddress")}


def _run(command: list[str], env: dict[str, str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, env=env, check=False, **kwargs)


def _refuse_on_failure(result: subprocess.CompletedProcess, capture: bool, summary: str) -> None:
    """One wording for a failed engine call: the summary, and the first
    line of stderr when it was captured."""
    if result.returncode == 0:
        return
    detail = (result.stderr or "").strip() if capture else ""
    raise TokenCrateError(summary + (f": {detail}" if detail else ""))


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
    cause = (result.stderr or "").strip().partition("\n")[0]
    return None, cause or f"exit status {result.returncode}"


def tool_output(command: list[str], env: dict[str, str]) -> str | None:
    """stdout of a host tool, or None when it did not succeed."""
    return run_tool(command, env)[0]


def compose_provider_version(name: str, env: dict[str, str]) -> str:
    """The Compose provider's version line. `podman compose version` prints
    Podman's own version first and the provider's line after it."""
    output = tool_output([name, "compose", "version"], env) or ""
    for line in output.splitlines():
        if "compose" in line.lower():
            return line.strip()
    return ""


def podman_compose_keeps_cdi(provider: str) -> bool:
    """`podman compose` can delegate to the Docker Compose plugin, which drops
    CDI `devices:` entries; the GPU path needs podman-compose. `provider` is
    the line `podman compose version` printed."""
    provider = provider.lower()
    return "docker-compose" not in provider and "docker compose" not in provider


def podman_rootless_crun(env: dict[str, str]) -> tuple[str, str]:
    """(rootless, runtime) as Podman reports them, or empty strings."""
    output = tool_output(["podman", "info", "--format", "{{.Host.Security.Rootless}}/{{.Host.OCIRuntime.Name}}"], env)
    if not output or "/" not in output:
        return "", ""
    rootless, _, runtime = output.strip().partition("/")
    return rootless, runtime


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
    provider: str = ""
    # Docker: the daemon's version, which is what the network options need.
    server_version: str = ""
    rootless: str = ""
    runtime: str = ""
    keeps_cdi: bool = True

    @property
    def usable(self) -> bool:
        """Reachable with a Compose provider; Podman also rootless with crun."""
        if not (self.reachable and self.provider):
            return False
        return self.name != "podman" or (self.rootless, self.runtime) == ("true", "crun")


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
    facts.provider = compose_provider_version(name, env)
    if name == "docker":
        server = tool_output(["docker", "version", "--format", "{{.Server.Version}}"], env)
        facts.server_version = (server or "").strip()
    if name == "podman" and facts.provider:
        facts.rootless, facts.runtime = podman_rootless_crun(env)
        facts.keeps_cdi = podman_compose_keeps_cdi(facts.provider)
    return facts


def render_group(engine: str, node: str) -> str:
    """The group a container needs to open a device node, as the engine
    spells it, or empty for a node everyone may read and write. Rootless
    Podman maps no host group into the container; crun's keep-groups keeps
    the caller's own, all of them, for access checks. Docker adds the
    node's group by number (devices.vendor_render_node and
    devices.kfd_problem refuse group 0)."""
    info = os.stat(node)
    if info.st_mode & 0o006 == 0o006:
        return ""
    return "keep-groups" if engine == "podman" else str(info.st_gid)


# The backend overlay of each device (compose/<service>-<backend>.yaml);
# `amd` takes LLM_AMD_BACKEND as devices.amd_backend resolves it, and a
# model service on `cpu` is compose.yaml itself.
DEVICE_BACKENDS = {"nvidia": "cuda", "cpu": "cpu"}
# The metrics collector's switch and directory for the llama service
# (LLM_DASHBOARD=true).
METRICS_OVERLAY = "compose/llama-metrics.yaml"


def model_files(engine: str, settings: Settings, model_overlays: bool) -> tuple[list[str], dict[str, str]]:
    """The Compose files of the model services after compose.yaml, which is
    their CPU configuration, and the variables they and the agent services
    read. With `model_overlays`: the backend overlay of each service on a
    GPU (the judge's only with LLM_JUDGE_SERVER on), then a render-group
    overlay for each service on `amd` whose node not everyone may open,
    then the metrics collector's with LLM_DASHBOARD on.
    The AMD node is the one render node of PCI vendor AMD
    (`devices.vendor_render_node`, which refuses a host with none or
    several); ROCm adds the compute node, whose group must be the render
    node's on Docker, which adds one group by number. Without
    `model_overlays` no device is looked up, so a call that starts no
    model service works when a device is gone."""
    variables = {"TOKENCRATE_JUDGE_TIMEOUT_MS": str(devices.JUDGE_TIMEOUT_MS[settings.judge_device])}
    if not model_overlays:
        return [], variables
    services = {"llama": (settings.device, "LLM_DEVICE")}
    if settings.judge_server:
        services["judge"] = (settings.judge_device, "LLM_JUDGE_DEVICE")
    backends = dict(DEVICE_BACKENDS)
    group = ""
    on_amd = [key for device, key in services.values() if device == "amd"]
    if on_amd:
        who = " and ".join(f"{key}=amd" for key in on_amd)
        node = devices.vendor_render_node("amd", who, devices.DRM_CLASS, devices.DRI_DIRECTORY)
        backends["amd"], _ = devices.amd_backend(
            settings.amd_backend, node, devices.KFD, devices.KFD_TOPOLOGY, devices.DRM_CLASS
        )
        nodes = [node]
        if backends["amd"] == "rocm":
            if problem := devices.kfd_problem(devices.KFD):
                raise TokenCrateError(f"{who} with the ROCm backend: {problem}; set LLM_AMD_BACKEND=vulkan")
            nodes.append(str(devices.KFD))
        groups = {render_group(engine, path) for path in nodes} - {""}
        if len(groups) > 1:
            raise TokenCrateError(
                f"{who} with the ROCm backend: {' and '.join(nodes)} open to different groups "
                f"({', '.join(sorted(groups))}), and Docker adds one; set LLM_AMD_BACKEND=vulkan"
            )
        group = groups.pop() if groups else ""
        variables["TOKENCRATE_AMD_RENDER_NODE"] = node
        if group:
            variables["TOKENCRATE_AMD_RENDER_GROUP"] = group
    files = []
    for service, (device, _key) in services.items():
        backend = backends[device]
        if backend != "cpu":
            files.append(f"compose/{service}-{backend}.yaml")
    if group:
        files += [
            f"compose/{service}-render-group.yaml" for service, (device, _) in services.items() if device == "amd"
        ]
    if settings.dashboard:
        files.append(METRICS_OVERLAY)
    return files, variables


@dataclass
class Engine:
    name: str
    settings: Settings

    @property
    def env(self) -> dict[str, str]:
        return self.settings.subprocess_env()

    def command(self, *args: str, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
        """Run an engine command (`podman ...` or `docker ...`)."""
        result = _run(
            [self.name, *args],
            self.env,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            text=True,
        )
        if check:
            _refuse_on_failure(result, capture, f"{self.name} {args[0]} failed")
        return result

    def compose(
        self,
        *args: str,
        compose_profiles: tuple[str, ...] = (),
        overlays: tuple[str, ...] = (),
        render_node: str = "",
        model_overlays: bool = False,
        capture: bool = False,
        check: bool = True,
        stdin: int | None = None,
        **extra: str,
    ) -> subprocess.CompletedProcess:
        """Run `engine compose` with the wrapper's file list, from the repository
        root: compose.yaml, with `model_overlays` (the builds and starts of
        `up`) the model services' device overlays (`model_files`), the
        engine's overlay, and `overlays`, the agent and session-proxy
        overlays of a start by name (compose/<name>.yaml), in the order the
        start chose (`session.Launch`). `stdin` is passed to the
        subprocess (`subprocess.DEVNULL` keeps a terminal the wrapper may not
        read from away from the container). `render_node` is the GPU render
        node an agent container gets (`session.render_node`), with the group
        that opens it (`render_group`)."""
        device_files, variables = model_files(self.name, self.settings, model_overlays)
        files = ["--file", "compose.yaml"]
        for overlay in device_files:
            files += ["--file", overlay]
        if self.name == "podman":
            files += ["--file", "compose/podman.yaml"]
        elif self.name == "docker":
            files += ["--file", "compose/docker.yaml"]
        for overlay in overlays:
            files += ["--file", f"compose/{overlay}.yaml"]
        group = render_group(self.name, render_node) if render_node else ""
        if render_node:
            files += ["--file", "compose/agent-render-node.yaml"]
        if group:
            files += ["--file", "compose/agent-render-group.yaml"]
        for profile in compose_profiles:
            files += ["--profile", profile]
        env = self.settings.subprocess_env(**extra)
        env.update(variables)
        # A user's Compose environment must not turn a targeted start into
        # removal of a sibling UI or a terminal `run` container.
        env["COMPOSE_REMOVE_ORPHANS"] = "false"
        # Podman rejects tmpfs uid=/gid=; U assigns the configured container
        # user. Docker accepts uid=/gid= and does not understand U.
        env["TOKENCRATE_HOME_OWNER"] = "U" if self.name == "podman" else f"uid={env['HOST_UID']},gid={env['HOST_GID']}"
        if render_node:
            env["TOKENCRATE_RENDER_NODE"] = render_node
        if group:
            env["TOKENCRATE_RENDER_GROUP"] = group
        if self.name == "podman":
            # Podman's OCI output cannot retain Dockerfile SHELL metadata; keep
            # the Bash/pipefail build semantics for every Podman-backed provider.
            env["BUILDAH_FORMAT"] = "docker"
        result = _run(
            [self.name, "compose", *files, "--env-file", "pins.env", *args],
            env,
            cwd=self.settings.root,
            stdin=stdin,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            text=True,
        )
        if check:
            _refuse_on_failure(
                result,
                capture,
                f"{self.name} compose {args[0] if args else ''} failed (status {result.returncode})",
            )
        return result

    @property
    def lock_file(self) -> Path:
        # One lock per project, whichever engine runs its stack (the stack
        # record below says which); the name is validated, so it is a safe
        # file name.
        return self.settings.build_dir / "locks" / f"{self.settings.project_name}.lock"

    @contextlib.contextmanager
    def lock(self, command: str = ""):
        """Serialize the steps that change this checkout's stack: the Compose
        `up`, `run`, and removal calls. An image build, a readiness wait,
        and the pre-flight of an agent start run without it: the build is
        content-addressed, the wait polls, and every pre-flight check
        refuses on its own when the stack moves. The holder writes its PID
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

    def containers(self, *, all_states: bool = True) -> list[dict]:
        result = self.command(
            "ps",
            *(["--all"] if all_states else []),
            "--quiet",
            "--filter",
            f"label={PROJECT_LABEL}={self.settings.project_name}",
            capture=True,
        )
        found = []
        for cid in result.stdout.split():
            inspected = self.command("inspect", "--format", "{{json .}}", cid, capture=True, check=False)
            if inspected.returncode:
                # A terminal run --rm may disappear between ps and inspect.
                if self.container_missing(inspected.stderr):
                    continue
                raise TokenCrateError(f"could not inspect container {cid}: {(inspected.stderr or '').strip()}")
            found.append(json.loads(inspected.stdout))
        return found

    @staticmethod
    def container_missing(message: str | None) -> bool:
        return any(
            text in (message or "").lower() for text in ("no such container", "no such object", "no container with")
        )

    def remove_containers(self, owned: list[dict]) -> None:
        for item in owned:
            for action in ("stop", "rm"):
                deadline = time.monotonic() + 30
                while True:
                    result = self.command(action, item["Id"], capture=True, check=False)
                    # Stopping a run --rm container also removes it. Docker
                    # may still be removing it when stop returns, so the
                    # `rm` is retried until that removal is done.
                    if not result.returncode or self.container_missing(result.stderr):
                        break
                    detail = (result.stderr or "").strip()
                    removing = "removal of container " in detail and "is already in progress" in detail
                    if not removing or time.monotonic() >= deadline:
                        raise TokenCrateError(f"{self.name} {action} failed: {detail}")
                    time.sleep(0.1)

    def require_port(self, name: str, port: str) -> None:
        """Accept an occupied port only when the named service or container
        publishes it (llama-forward is one service; a UI forwarder is one container
        of the shared `ui-forward` service); an empty name accepts none."""
        for item in self.containers(all_states=False):
            if publishes(item, port):
                holder = (item.get("Name") or "").lstrip("/")
                if name and name in (item["Config"]["Labels"].get(SERVICE_LABEL), holder):
                    return
                raise TokenCrateError(f"host port {port} belongs to the container {holder}; choose another port")
        if cause := loopback_bind_error(port):
            advice = "choose a higher one" if cause.endswith(UNPRIVILEGED_HINT) else "choose another port"
            raise TokenCrateError(f"cannot use host port {port}: {cause}; {advice}")

    def container_ids(self, service: str, *, all_states: bool = False) -> list[str]:
        """The running container(s) of one service of this Compose project
        (every state with all_states), asked from the engine directly
        through the standard Compose labels."""
        result = self.command(
            "ps",
            *(["--all"] if all_states else []),
            "--quiet",
            "--filter",
            f"label={PROJECT_LABEL}={self.settings.project_name}",
            "--filter",
            f"label={SERVICE_LABEL}={service}",
            capture=True,
        )
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def llama_container_ids(self) -> list[str]:
        return self.container_ids("llama")

    def running_llama_id(self) -> str:
        ids = self.llama_container_ids()
        if not ids:
            raise TokenCrateError("the llama container is not running (run: bash bin/tokencrate up)")
        if len(ids) > 1:
            raise TokenCrateError("multiple running llama containers were found for this Compose project")
        return ids[0]

    def network_document(self, network: str, *, missing_ok: bool = False) -> dict | None:
        """`network inspect` of one Compose network of this project, as the
        engine reports it; with missing_ok, None for a network the engine
        does not know."""
        name = f"{self.settings.project_name}_{network}"
        result = self.command("network", "inspect", "--format", "{{json .}}", name, capture=True, check=not missing_ok)
        if result.returncode != 0:
            return None
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise TokenCrateError(f"{self.name} network inspect {name} returned invalid JSON") from error

    def network_gateway(self, network: str, *, missing_ok: bool = False) -> str:
        """The gateway address of one Compose network of this project
        (Docker: `IPAM.Config[].Gateway`; Podman: `subnets[].gateway`), or
        an empty string when the network has none, which is what Docker's
        isolated gateway mode leaves, or (with missing_ok) does not exist."""
        document = self.network_document(network, missing_ok=missing_ok) or {}
        subnets = (document.get("IPAM") or {}).get("Config") or document.get("subnets") or []
        for subnet in subnets:
            gateway = subnet.get("Gateway") or subnet.get("gateway") if isinstance(subnet, dict) else None
            if gateway:
                return str(gateway)
        return ""

    def container_networks(self, container_id: str) -> dict:
        """A container's networks by full name (`NetworkSettings.Networks`
        on both engines), empty when the engine no longer knows it."""
        result = self.command(
            "inspect", "--format", "{{json .NetworkSettings.Networks}}", container_id, capture=True, check=False
        )
        try:
            return (json.loads(result.stdout or "null") or {}) if result.returncode == 0 else {}
        except json.JSONDecodeError:
            return {}

    def network_address(self, container_id: str, network: str) -> str:
        """The IPv4 address of a container on one Compose network of this
        project (`<project>_<network>`), or an empty string when it is not
        attached there or the engine no longer knows it."""
        networks = self.container_networks(container_id)
        return str((networks.get(f"{self.settings.project_name}_{network}") or {}).get("IPAddress") or "")

    def network_subnets(self, network: str) -> list[str]:
        """The subnets of one Compose network of this project, as the
        engine reports them (Docker: `IPAM.Config[].Subnet`; Podman:
        `subnets[].subnet`)."""
        document = self.network_document(network) or {}
        subnets = (document.get("IPAM") or {}).get("Config") or document.get("subnets") or []
        return [str(item.get("Subnet") or item.get("subnet")) for item in subnets if isinstance(item, dict)]

    def create_network(self, network: str) -> None:
        """An internal network of this project that no Compose file
        creates, isolated as compose/docker.yaml isolates Compose's: the
        project label lets `down` remove it with the others, and the
        wrapper label (this process) keeps `stale.sweep` away from it
        while the start that created it runs."""
        options = [
            "--label",
            f"{PROJECT_LABEL}={self.settings.project_name}",
            "--label",
            f"{WRAPPER_LABEL}={process_mark(os.getpid())}",
            "--internal",
        ]
        if self.name == "docker":
            options += [
                "--opt",
                "com.docker.network.bridge.gateway_mode_ipv4=isolated",
                "--opt",
                "com.docker.network.bridge.gateway_mode_ipv6=isolated",
            ]
        self.command("network", "create", *options, f"{self.settings.project_name}_{network}", capture=True)

    def remove_network(self, network: str) -> None:
        """Remove one network of this project; one the engine does not know
        is gone already."""
        name = f"{self.settings.project_name}_{network}"
        result = self.command("network", "rm", name, capture=True, check=False)
        detail = (result.stderr or "").strip()
        if result.returncode and not any(text in detail.lower() for text in ("no such network", "not found")):
            raise TokenCrateError(f"{self.name} network rm {name} failed: {detail or result.returncode}")

    def remove_network_id(self, network_id: str) -> bool:
        """Remove the network with this ID (`network rm` takes an ID on both
        engines), and say whether this call removed it: False when the
        engine no longer knows it, as after a start removed it and created
        another under the same name."""
        result = self.command("network", "rm", network_id, capture=True, check=False)
        detail = (result.stderr or "").strip()
        if not result.returncode:
            return True
        if any(text in detail.lower() for text in ("no such network", "not found")):
            return False
        raise TokenCrateError(f"{self.name} network rm {network_id} failed: {detail or result.returncode}")

    def bridge_forwarding(self, interface: str) -> tuple[str, str]:
        """(flag, cause): the IPv4 `forwarding` flag ("0" or "1") of a bridge
        in rootless Podman's network namespace, where the engine keeps its
        bridges, and an empty cause; or an empty flag and the first line of
        what went wrong, which is `No such file or directory` while no
        container uses the network and the bridge does not exist yet."""
        result = self.command(
            "unshare",
            "--rootless-netns",
            "cat",
            f"/proc/sys/net/ipv4/conf/{interface}/forwarding",
            capture=True,
            check=False,
        )
        if result.returncode == 0:
            return result.stdout.strip(), ""
        return "", (result.stderr or "").strip().partition("\n")[0] or f"exit status {result.returncode}"

    def foreign_container(self, name: str) -> bool:
        """Whether a container of this name exists that this Compose project
        did not create (by its project label); false for a name the engine
        does not know."""
        result = self.command("inspect", "--format", "{{json .}}", name, capture=True, check=False)
        if result.returncode != 0:
            return False
        labels = (json.loads(result.stdout).get("Config") or {}).get("Labels") or {}
        return labels.get(PROJECT_LABEL) != self.settings.project_name

    def container_state(self, container_id: str) -> str:
        """`.State.Status` of a container, by id or name (running, exited,
        ...), or `removed` when the engine no longer knows the container."""
        result = self.command("inspect", "--format", "{{.State.Status}}", container_id, capture=True, check=False)
        return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "removed"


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
NO_USABLE_ENGINE = "neither Podman nor Docker has both a reachable engine and Compose provider"
RUN_DOCTOR = "run: bash bin/tokencrate doctor"
COMPOSE_PLUGIN_DROPS_CDI = "the Podman compose provider is the Docker Compose plugin, which drops CDI GPU devices"
INSTALL_PODMAN_COMPOSE = (
    "install podman-compose, or set LLM_DEVICE (and LLM_JUDGE_DEVICE with the judge server) to amd or cpu"
)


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


def detect(settings: Settings, *, launching: bool = True, selection: Selection | None = None) -> Engine:
    """The engine every command uses; `selection` is what `doctor.gather`
    already probed, so `up` probes once. The stack record decides when
    CONTAINER_ENGINE is unset and refuses a setting that disagrees."""
    recorded = recorded_engine(settings)
    if selection is None:
        selection = select(settings.subprocess_env(), requested_engine(settings))
    if selection.unsupported:
        raise TokenCrateError(unsupported_engine(selection.unsupported))
    facts = selection.chosen
    if facts is None:
        raise TokenCrateError(f"{NO_USABLE_ENGINE}; {RUN_DOCTOR}")
    if recorded and facts.name != recorded:
        raise TokenCrateError(stack_runs_on(recorded, facts.name))
    if not facts.usable:
        raise TokenCrateError(
            f"{facts.name} needs a reachable engine and a working Compose provider (Podman: rootless with crun); "
            f"{RUN_DOCTOR}"
        )
    if launching and facts.name == "podman" and settings.uses("nvidia") and not facts.keeps_cdi:
        raise TokenCrateError(f"{COMPOSE_PLUGIN_DROPS_CDI}; {INSTALL_PODMAN_COMPOSE}")
    return Engine(facts.name, settings)
