"""What a container is, and the one place that spells it for an engine.

A `Container` says what differs between containers. The hardening every one
gets is no field: `run_arguments` writes it, so no container can be
described without it. Nothing here starts a process or reads a setting.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass

# The labels: on everything the project it belongs to, on a container its role
# and the digest of its description (`spec_digest`).
PROJECT_LABEL = "io.tokencrate.project"
ROLE_LABEL = "io.tokencrate.role"
SPEC_LABEL = "io.tokencrate.spec"
# The digest of the file a container reads once, at its start: the mount
# names only the path, so without the label an edit would go unnoticed.
CONFIG_LABEL = "io.tokencrate.config-sha256"
# The model server's second such file, its chat UI's defaults. Apart, because
# a session refuses to start while the first differs, and needs no chat UI.
UI_CONFIG_LABEL = "io.tokencrate.ui-config-sha256"
# Its chat templates, which `models.ini` names by path; apart as above.
CHAT_TEMPLATES_LABEL = "io.tokencrate.chat-templates-sha256"
# On everything a session starts: the session (`services.Session.id`), the
# browser UI's name, and the process that started it (`session.process_mark`),
# so that `stale.sweep` leaves a start that still runs alone.
SESSION_LABEL = "io.tokencrate.session"
UI_LABEL = "io.tokencrate.ui"
WRAPPER_LABEL = "io.tokencrate.wrapper"
# What both engines accept as a volume name; they bind any other source as a host path.
VOLUME_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")


@dataclass(frozen=True)
class Host:
    """The engine and user a container runs under, and the project it belongs to."""

    engine: str  # podman | docker
    project: str
    uid: int
    gid: int


@dataclass(frozen=True)
class Mount:
    source: str  # a host path, or with `volume` a volume's name
    target: str
    read_only: bool = True
    volume: bool = False


@dataclass(frozen=True)
class Tmpfs:
    target: str
    size: str
    mode: str = "1777"
    exec: bool = False
    owned: bool = False  # by the container's user instead of root


@dataclass(frozen=True)
class Container:
    name: str
    image: str
    role: str
    built: bool = True  # by this project, so never pulled; False for a digest-pinned upstream image
    entrypoint: str = ""  # the image's own when empty
    command: tuple[str, ...] = ()
    network: str = "none"  # none | publish (host ports) | out (a route out)
    ports: tuple[tuple[int, int], ...] = ()  # (host, container)
    environment: tuple[tuple[str, str], ...] = ()
    mounts: tuple[Mount, ...] = ()
    tmpfs: tuple[Tmpfs, ...] = ()
    labels: tuple[tuple[str, str], ...] = ()
    pids_limit: int = 64
    memory: str = ""
    seccomp: str = ""  # a profile's path; the engine's own when empty
    sysctls: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()  # as the engine spells them (devices.render_group)
    restart: str = "no"
    stop_timeout: int | None = None
    workdir: str = ""
    hostname: str = ""  # the engine's random one when empty

    def __post_init__(self) -> None:
        """Refuses the values that would undo what `run_arguments` promises."""
        if self.seccomp and not self.seccomp.startswith("/"):
            raise ValueError(f"{self.name}: seccomp takes a profile's absolute path: {self.seccomp!r}")
        if self.pids_limit < 1:  # no limit, to the engines
            raise ValueError(f"{self.name}: pids_limit must be 1 or more: {self.pids_limit}")
        for label, _ in self.labels:
            if label.partition("=")[0] in (PROJECT_LABEL, ROLE_LABEL, SPEC_LABEL):
                raise ValueError(f"{self.name}: run_arguments writes the label {label} itself")
        for mount in self.mounts:
            if mount.volume and not VOLUME_NAME_RE.fullmatch(mount.source):
                raise ValueError(f"{self.name}: not a volume name: {mount.source!r}")


@dataclass(frozen=True)
class Volume:
    """A tmpfs volume that holds Unix sockets, open to the host user alone."""

    name: str
    labels: tuple[tuple[str, str], ...] = ()


# Docker's client gives a container the proxies of ~/.docker/config.json,
# with their passwords, unless it sets the variable itself, if only to nothing.
PROXY_VARIABLES = tuple(
    spelling
    for name in ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy", "no_proxy")
    for spelling in (name, name.upper())
)


def network_name(host: Host, network: str) -> str:
    """The engine's name for a `Container.network`. pasta gives each Podman
    container a network stack of its own; Docker needs a bridge for each kind."""
    if network == "none":
        return "none"
    docker = {"publish": f"{host.project}_pub", "out": f"{host.project}_out"}[network]
    return "pasta" if host.engine == "podman" else docker


def _pairs(flag: str, values: tuple[str, ...] | list[str]) -> list[str]:
    return [argument for value in values for argument in (flag, value)]


def _labels(labels: tuple[tuple[str, str], ...]) -> list[str]:
    return _pairs("--label", [f"{name}={value}" for name, value in labels])


def _mount(mount: Mount) -> list[str]:
    if mount.volume:
        return ["--volume", f"{mount.source}:{mount.target}:{'ro' if mount.read_only else 'rw'}"]
    # --mount refuses a missing source, where Docker's --volume creates a
    # directory owned by root. Its value is one CSV record on both engines,
    # so a path may hold a comma or a colon.
    record = io.StringIO()
    fields = ["type=bind", f"source={mount.source}", f"target={mount.target}"]
    csv.writer(record, lineterminator="").writerow(fields + (["readonly"] if mount.read_only else []))
    return ["--mount", record.getvalue()]


def _tmpfs(host: Host, tmpfs: Tmpfs) -> list[str]:
    # exec or noexec is always written: left out, Docker mounts noexec and Podman exec.
    options = ["rw", "exec" if tmpfs.exec else "noexec", "nosuid", "nodev", f"mode={tmpfs.mode}"]
    if tmpfs.owned:
        options.append("U" if host.engine == "podman" else f"uid={host.uid},gid={host.gid}")
    return ["--tmpfs", f"{tmpfs.target}:{','.join([*options, f'size={tmpfs.size}'])}"]


def _description(host: Host, container: Container) -> list[str]:
    """Everything after `run` that is the container's, not one start's."""
    user = f"{host.uid}:{host.gid}"
    arguments = ["--name", container.name, "--init", "--read-only", "--cap-drop", "ALL"]
    # SELinux would keep the container from the user's files unless they are
    # relabelled. Without SELinux the second option changes nothing.
    arguments += ["--security-opt", "no-new-privileges", "--security-opt", "label=disable", "--user", user]
    if host.engine == "podman":
        # The host user keeps its IDs inside, so files in bind mounts keep
        # their owner. Without the other two, Podman passes on the caller's
        # notify socket and proxy variables.
        arguments += ["--userns", f"keep-id:uid={host.uid},gid={host.gid}"]
        arguments += ["--sdnotify", "ignore", "--http-proxy=false"]
    if container.seccomp:
        arguments += ["--security-opt", f"seccomp={container.seccomp}"]
    arguments += ["--pull", "never" if container.built else "missing", "--restart", container.restart]
    arguments += ["--pids-limit", str(container.pids_limit)]
    if container.memory:
        arguments += ["--memory", container.memory]
    if container.stop_timeout is not None:
        arguments += ["--stop-timeout", str(container.stop_timeout)]
    arguments += ["--network", network_name(host, container.network)]
    # Loopback only: the one place that writes a host address.
    arguments += _pairs("--publish", [f"127.0.0.1:{outside}:{inside}" for outside, inside in container.ports])
    arguments += _pairs("--sysctl", container.sysctls)
    arguments += _pairs("--device", container.devices)
    arguments += _pairs("--group-add", container.groups)
    for tmpfs in container.tmpfs:
        arguments += _tmpfs(host, tmpfs)
    for mount in container.mounts:
        arguments += _mount(mount)
    environment = dict(container.environment)
    if host.engine == "docker":
        environment = dict.fromkeys(PROXY_VARIABLES, "") | environment
    arguments += _pairs("--env", [f"{name}={value}" for name, value in environment.items()])
    arguments += _labels((*container.labels, (PROJECT_LABEL, host.project), (ROLE_LABEL, container.role)))
    if container.workdir:
        arguments += ["--workdir", container.workdir]
    if container.hostname:
        arguments += ["--hostname", container.hostname]
    if container.entrypoint:
        arguments += ["--entrypoint", container.entrypoint]
    return [*arguments, container.image, *container.command]


def spec_digest(host: Host, container: Container, image_id: str) -> str:
    """The value of SPEC_LABEL: a running container that carries it is the
    one `run_arguments` would start. The image ID is in it because a rebuilt
    image keeps its name."""
    description = json.dumps([image_id, *_description(host, container)])
    return hashlib.sha256(description.encode()).hexdigest()


def run_arguments(
    host: Host,
    container: Container,
    image_id: str,
    *,
    detach: bool = False,
    remove: bool = False,
    tty: bool = False,
    stdin: bool = False,
) -> list[str]:
    """The engine's arguments that start the container."""
    start = {"--detach": detach, "--rm": remove, "--tty": tty, "--interactive": stdin}
    return [
        "run",
        *(flag for flag, wanted in start.items() if wanted),
        *_labels(((SPEC_LABEL, spec_digest(host, container, image_id)),)),
        *_description(host, container),
    ]


def volume_options(host: Host) -> dict[str, str]:
    """The driver options of every `Volume`. Both engines report them in
    `volume inspect` as given here; Podman adds keys of its own."""
    # Root of the rootless user namespace is the host user.
    uid, gid = (0, 0) if host.engine == "podman" else (host.uid, host.gid)
    return {
        "type": "tmpfs",
        "device": "tmpfs",
        "o": f"uid={uid},gid={gid},mode=0700,size=1m,nosuid,nodev,noexec",
    }


def volume_arguments(host: Host, volume: Volume) -> list[str]:
    """The engine's arguments that create the volume."""
    options = [f"{key}={value}" for key, value in volume_options(host).items()]
    labels = _labels((*volume.labels, (PROJECT_LABEL, host.project)))
    return ["volume", "create", *labels, *_pairs("--opt", options), volume.name]
