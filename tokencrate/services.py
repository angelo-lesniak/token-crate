"""What each container of this project gets, and why: the one place to read
its image, network, mounts, environment, and limits.

Only publishers (host ports) and session proxies (a route out) have a
network. Everything else meets through Unix sockets, one directory for each
purpose, each a volume mounted into exactly the containers that need it:

    /run/tc/model   the model server     read by its publisher and sessions
    /run/tc/judge   the judge server     read by sessions with the judge
    /run/tc/proxy   a session's proxy    read by that session alone
    /run/tc/in      a session's servers  read by that session's publishers

A socket has the same path in every container. The container that listens
mounts the directory writable, every other one read-only, so none can put a
socket of its own in another's place. Programs in a session speak TCP:
services/agents/shim.js joins loopback ports to the sockets.

A function here returns a `Container`; `containers.run_arguments` adds the
hardening all of them share. It reads settings, pins, the files whose digest
a label carries, and the GPU's device nodes; it starts and writes nothing.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from . import TokenCrateError, allowlists, devices, images, keyfiles, profiles
from .agenthome import MEMORY_DIRECTORY, persistent_directories
from .containers import Container, Host, Mount, Tmpfs, Volume
from .engine import WRAPPER_LABEL, render_group
from .env import Settings
from .features import Feature

# The digest of the file a container reads once, at its start: the mount
# names only the path, so without the label an edit would go unnoticed.
CONFIG_LABEL = "io.tokencrate.config-sha256"
# The session a container or volume belongs to (`Session.id`), and the
# browser UI (its name).
SESSION_LABEL = "io.tokencrate.session"
UI_LABEL = "io.tokencrate.ui"
# The roles of the containers an agent runs in; the others serve them.
SESSION_ROLES = ("agent", "ui")

SOCKETS = "/run/tc"
MODEL_SOCKET = f"{SOCKETS}/model/llama.sock"
JUDGE_SOCKET = f"{SOCKETS}/judge/judge.sock"
PROXY_SOCKET = f"{SOCKETS}/proxy/proxy.sock"

# Where a session finds the model services on its own loopback. Not 8080 and
# 8081: a project's server on one of those would find the port taken.
MODEL_PORT = 4201
JUDGE_PORT = 4202
JUDGE_URL = f"http://judge:{JUDGE_PORT}"
PROXY_URL = f"http://127.0.0.1:{allowlists.FORWARD_PORT}"
# The names that are loopback in a session (services/agents/hosts).
NO_PROXY = "localhost,127.0.0.1,::1,llama,judge"
# The port a model server, its publisher, and a UI's forwarder listen on in
# their own containers.
SERVICE_PORT = 8080

ETC = "/etc/tokencrate"
HOME = "/home/agent"
# The judge's weights (config/weights/kev-4b-q4-k-m.toml).
JUDGE_MODEL = "/models/ggml-org/Kev-4B-GGUF/Kev-4B-Q4_K_M.gguf"

# The profile of every container that runs no code of a session or a project:
# the engine's own, which it applies when none is named.
ENGINE_SECCOMP = ""

# A new network namespace takes over the host's ip_forward. A container on a
# network routes nothing for its neighbours there.
ROUTES_NOTHING = "net.ipv4.ip_forward=0"
# No container has a capability, so ports below 1024 need this.
ANY_PORT = "net.ipv4.ip_unprivileged_port_start=0"


@dataclass(frozen=True)
class Session:
    """One start of a terminal agent or a browser UI: what its containers and
    volumes are derived from."""

    name: str  # of the agent or UI container: tokencrate-<id>
    project: Path
    home: Path  # on the host; only the retained directories are mounted
    features_tag: str  # names the image (features.render)
    pids_limit: int
    wrapper: str  # engine.process_mark of the process that starts it
    profile: str = ""  # empty without a model server
    skills: str = ""  # <source>/<skill>, comma-separated
    access: str = "offline"  # offline | filtered | report
    log: Path | None = None  # the proxy's, for filtered and report
    judge: bool = False  # the judge feature with a running judge server
    memory: Path | None = None  # the store of `--memory`
    copies: tuple[keyfiles.SessionKeys, ...] = ()
    render_node: str = ""
    ports: tuple[tuple[int, int], ...] = ()  # published: (host, session)
    ui: Feature | None = None

    @property
    def id(self) -> str:
        return self.name.removeprefix("tokencrate-")

    @property
    def proxied(self) -> bool:
        return self.access != "offline"


def session_directory(settings: Settings, session_id: str) -> Path:
    """The rendered proxy configuration of a session; its key copies are
    beside it (`keyfiles.private_directory`)."""
    return settings.build_dir / "sessions" / session_id


# --- Volumes ----------------------------------------------------------------


def model_volume(host: Host) -> Volume:
    return Volume(f"{host.project}-model")


def judge_volume(host: Host) -> Volume:
    """Apart from the model's, so that a session without the judge sees no
    socket of it, and the judge cannot take the model's place."""
    return Volume(f"{host.project}-judge")


def session_volumes(host: Host, session: Session) -> dict[str, Volume]:
    """The volumes a session has of its own, by directory: `proxy` with a
    route out, `in` when the host reaches one of its ports. A plain offline
    terminal session has none."""
    wanted = {"proxy": session.proxied, "in": bool(session.ports or session.ui)}
    return {
        directory: Volume(f"{host.project}-{session.id}-{directory}", _labels(session))
        for directory, needed in wanted.items()
        if needed
    }


def _sockets(directory: str, volume: Volume, *, read_only: bool = True) -> Mount:
    return Mount(volume.name, f"{SOCKETS}/{directory}", read_only, volume=True)


def _published_socket(port: int) -> str:
    return f"{SOCKETS}/in/{port}.sock"


def _labels(session: Session) -> tuple[tuple[str, str], ...]:
    """What finds everything of a session again: `ui stop`, and the sweep
    after a wrapper that was killed."""
    ui = ((UI_LABEL, session.ui.name),) if session.ui else ()
    return ((SESSION_LABEL, session.id), (WRAPPER_LABEL, session.wrapper), *ui)


# --- The model services -----------------------------------------------------


def llama(host: Host, settings: Settings) -> Container:
    """The model server: llama-server as a router over the rendered profiles,
    one model loaded at a time. It has no network because it downloads the
    image URLs of a request itself, and no switch turns that off."""
    models_ini = settings.build_dir / profiles.CONFIG_FILE_NAME
    container = _model_server(
        host,
        settings,
        role="llama",
        device=settings.device,
        device_key="LLM_DEVICE",
        socket=MODEL_SOCKET,
        sockets=_sockets("model", model_volume(host), read_only=False),
        arguments=(
            *("--models-preset", f"{ETC}/models.ini", "--models-max", "1"),
            *("--ui-config-file", f"{ETC}/ui-config.json"),
        ),
    )
    mounts = [
        Mount(str(models_ini), f"{ETC}/models.ini"),
        Mount(str(settings.config_dir / "chat-templates"), f"{ETC}/chat-templates"),
        Mount(str(settings.config_dir / "llama" / "ui-config.json"), f"{ETC}/ui-config.json"),
    ]
    environment = container.environment
    if settings.dashboard:
        # The entrypoint starts the metrics collector beside the server; its
        # day files are the one host directory a model service writes.
        environment += (("LLM_DASHBOARD", "true"),)
        mounts.append(Mount(str(settings.metrics_dir), "/var/lib/tokencrate/metrics", read_only=False))
    return replace(
        container,
        environment=environment,
        mounts=(*container.mounts, *mounts),
        labels=((CONFIG_LABEL, _digest(models_ini)),),
    )


def judge(host: Host, settings: Settings) -> Container:
    """The decision model of the judge feature: a second llama-server beside
    the default profile, with one model and no router. It keeps no state and
    holds no secret."""
    return _model_server(
        host,
        settings,
        role="judge",
        device=settings.judge_device,
        device_key="LLM_JUDGE_DEVICE",
        socket=JUDGE_SOCKET,
        sockets=_sockets("judge", judge_volume(host), read_only=False),
        arguments=(
            *("--model", JUDGE_MODEL, "--alias", "kev-4b", "--ctx-size", "8192", "--parallel", "1"),
            *("--gpu-layers", "all", "--fit", "off", "--no-webui", "--no-slots"),
        ),
    )


def model_publisher(host: Host, settings: Settings) -> Container:
    """The model server's port on the host's loopback. `up` keeps it while
    nothing changed, hence the label for the script it runs."""
    return _publisher(
        settings,
        name=f"{host.project}-llama-publish",
        role="model-publish",
        script="shim.js",
        arguments=(f"pub:{SERVICE_PORT}={MODEL_SOCKET}",),
        sockets=_sockets("model", model_volume(host)),
        ports=((int(settings.port), SERVICE_PORT),),
        labels=((CONFIG_LABEL, _digest(settings.root / "services" / "agents" / "shim.js")),),
        restart=settings.get("RESTART_POLICY"),
    )


def _model_server(
    host: Host,
    settings: Settings,
    *,
    role: str,
    device: str,
    device_key: str,
    socket: str,
    sockets: Mount,
    arguments: tuple[str, ...],
) -> Container:
    gpu = _gpu(host, settings, device, device_key)
    pids_limit = settings.get("LLM_PIDS_LIMIT")
    if not re.fullmatch("[1-9][0-9]*", pids_limit):
        raise TokenCrateError(f"LLM_PIDS_LIMIT must be a number of processes, 1 or more, not {pids_limit!r}")
    return Container(
        name=f"{host.project}-{role}",
        image=images.llama(settings, device).name,
        role=role,
        entrypoint="/bin/sh",
        command=(
            *("/opt/tokencrate/entrypoint.sh", "/app/llama-server"),
            # Loopback for what runs in the container: the health check and
            # the metrics collector.
            *("--host", f"127.0.0.1,{socket}", "--port", str(SERVICE_PORT)),
            *arguments,
        ),
        environment=(
            # The entrypoint removes a socket file a killed server left:
            # llama-server does not start over one.
            ("TOKENCRATE_SOCKET", socket),
            # The device below is the only one; the image's own
            # NVIDIA_VISIBLE_DEVICES=all must not add a second set.
            ("NVIDIA_VISIBLE_DEVICES", "void"),
            # Model files come from the mounted library, never from a URL.
            ("LLAMA_ARG_OFFLINE", "1"),
            # A page of another site cannot read an answer. The built-in UI
            # is same-origin and needs no permission.
            ("LLAMA_ARG_CORS_ORIGINS", "localhost"),
            ("HOME", "/tmp"),
            ("LLAMA_CACHE", "/tmp/llama-cache"),
            *gpu.environment,
        ),
        mounts=(sockets, Mount(str(settings.weights_dir), "/models"), *_name_files(settings)),
        tmpfs=(Tmpfs("/tmp", settings.get("LLM_TMPFS_SIZE")),),
        pids_limit=int(pids_limit),
        # No limit: how much system memory a model takes depends on the
        # profile, and `doctor` checks that it fits.
        memory="",
        seccomp=ENGINE_SECCOMP,
        devices=gpu.devices,
        groups=gpu.groups,
        restart=settings.get("RESTART_POLICY"),
        # An idle server ends in seconds; a minute covers a busy one.
        stop_timeout=60,
    )


class Gpu(NamedTuple):
    environment: tuple[tuple[str, str], ...] = ()
    devices: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()


def _gpu(host: Host, settings: Settings, device: str, key: str) -> Gpu:
    """What a model service needs for its device (the setting `key`): on
    `nvidia` the CDI device GPU_DEVICE names, on `amd` the one render node of
    that vendor, with ROCm the compute node too, and the groups that open
    them. No other GPU and no other device is passed."""
    if device == "nvidia":
        environment = (
            ("NVIDIA_DRIVER_CAPABILITIES", "compute,utility"),
            # The CUDA backend multiplies fp32 matrices as TF32 unless told
            # otherwise, which cost GLM-5.3-Flash a tenth of its top-1
            # agreement (0.9995 to 0.896).
            ("NVIDIA_TF32_OVERRIDE", "0"),
            ("CUDA_CACHE_PATH", "/tmp/cuda-cache"),
        )
        return Gpu(environment, (settings.get("GPU_DEVICE"),))
    if device != "amd":
        return Gpu()
    node = devices.vendor_render_node("amd", f"{key}=amd", devices.DRM_CLASS, devices.DRI_DIRECTORY)
    nodes = [node]
    backend, _ = devices.amd_backend(settings.amd_backend, node, devices.KFD, devices.KFD_TOPOLOGY, devices.DRM_CLASS)
    if backend == "rocm":
        if problem := devices.kfd_problem(devices.KFD):
            raise TokenCrateError(f"{key}=amd with the ROCm backend: {problem}; set LLM_AMD_BACKEND=vulkan")
        nodes.insert(0, str(devices.KFD))
    return Gpu(devices=tuple(nodes), groups=_groups(host, nodes))


def _groups(host: Host, nodes: Iterable[str]) -> tuple[str, ...]:
    """The groups that open device nodes not everyone may open."""
    return tuple(sorted({render_group(host.engine, node) for node in nodes} - {""}))


# --- Sessions ---------------------------------------------------------------


def agent(host: Host, settings: Settings, session: Session, command: tuple[str, ...] = ()) -> Container:
    """A terminal session. `command` replaces the image's `pi`."""
    volumes = session_volumes(host, session)
    # One tmpfs for the home and for each directory above a mount in it: an
    # engine creates a missing one owned by root.
    retained = persistent_directories("pi", session.ui.ui.state if session.ui else None)
    above = {str(parent) for path in retained for parent in (PurePosixPath(HOME) / path).parents}
    return Container(
        name=session.name,
        image=images.agent(settings, session.features_tag).name,
        role="agent",
        command=command,
        # A server of the project may listen on port 80, as on the host.
        sysctls=(ANY_PORT,),
        # The name of the loopback address, which the hosts file resolves and
        # no request is proxied for.
        hostname="localhost",
        # Docker's default profile on both engines: Podman's own lets a
        # process create user namespaces.
        seccomp=str(settings.root / "services" / "agents" / "seccomp.json"),
        memory=settings.get("LLM_AGENT_MEMORY_LIMIT"),
        pids_limit=session.pids_limit,
        workdir=str(session.project),
        environment=_session_environment(settings, session),
        tmpfs=(
            # exec: a toolchain builds a program under /tmp and runs it. The
            # project directory is executable too, so this opens nothing.
            Tmpfs("/tmp", settings.get("LLM_AGENT_TMPFS_SIZE"), exec=True),
            Tmpfs("/run/tokencrate", "64m"),
            *(
                Tmpfs(path, "256m", mode="0750", exec=True, owned=True)
                for path in sorted(path for path in above if path.startswith(HOME))
            ),
        ),
        mounts=(
            *_session_files(settings, session, retained),
            *((_sockets("model", model_volume(host)),) if settings.model_server else ()),
            *((_sockets("judge", judge_volume(host)),) if session.judge else ()),
            # The proxy listens in its directory, the session in `in`.
            *(_sockets(kind, volume, read_only=kind != "in") for kind, volume in volumes.items()),
        ),
        labels=_labels(session),
        devices=(session.render_node,) if session.render_node else (),
        groups=_groups(host, (session.render_node,)) if session.render_node else (),
    )


def ui(host: Host, settings: Settings, session: Session) -> Container:
    """A browser UI: a session that runs the UI's daemon instead of `pi`."""
    spec = session.ui.ui
    container = agent(host, settings, session, (spec.command,))
    return replace(
        container,
        role="ui",
        environment=(*container.environment, ("TOKENCRATE_UI_PORT", str(spec.port))),
    )


def _session_files(settings: Settings, session: Session, retained: tuple[str, ...]) -> tuple[Mount, ...]:
    """The host files of a session. It writes the project, the retained
    directories of its home, and with `--memory` the memory store, which may
    be the one all projects share; nothing else."""
    root = settings.root
    model_list = profiles.PI_MODEL_LIST if settings.model_server else profiles.PI_CLOUD_ONLY_LIST
    private = keyfiles.private_directory(session_directory(settings, session.id))
    return (
        # At its host path, so a path in the agent's output is the host's.
        Mount(str(session.project), str(session.project), read_only=False),
        *(Mount(str(session.home / path), f"{HOME}/{path}", read_only=False) for path in retained),
        *((Mount(str(session.memory), f"{HOME}/{MEMORY_DIRECTORY}", read_only=False),) if session.memory else ()),
        Mount(str(root / "config" / "agents" / "pi"), f"{ETC}/agent"),
        Mount(str(settings.build_dir / model_list), f"{ETC}/agent-generated/models.json"),
        Mount(str(settings.skills_dir), "/opt/tokencrate/skills"),
        Mount(str(settings.local_skills_dir), "/opt/tokencrate/skills-local"),
        *(Mount(str(private / copy.filename), copy.target) for copy in session.copies),
        _script(settings, "shim.js"),
        *_name_files(settings),
    )


def _session_environment(settings: Settings, session: Session) -> tuple[tuple[str, str], ...]:
    author, email = settings.get("GIT_AUTHOR_NAME"), settings.get("GIT_AUTHOR_EMAIL")
    environment = {
        "HOME": HOME,
        "XDG_CONFIG_HOME": f"{HOME}/.config",
        "XDG_CACHE_HOME": "/tmp/cache",
        "XDG_STATE_HOME": f"{HOME}/.local/state",
        "npm_config_cache": "/tmp/npm",
        "UMASK": settings.get("UMASK"),
        "TOKENCRATE_AGENT": "pi",
        "TOKENCRATE_PROFILE": session.profile,
        "TOKENCRATE_SKILLS": session.skills,
        "TOKENCRATE_PROJECT_DIR": str(session.project),
        "TOKENCRATE_SHIM": " ".join(_shim(settings, session)),
        # Empty: the judge feature, if selected, stays off.
        "TOKENCRATE_JUDGE_URL": JUDGE_URL if session.judge else "",
        "TOKENCRATE_JUDGE_TIMEOUT_MS": str(devices.JUDGE_TIMEOUT_MS[settings.judge_device]),
        # Empty values are unset by the entrypoint.
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": author,
        "GIT_COMMITTER_EMAIL": email,
    }
    if session.proxied:
        # Both spellings, since curl reads only the lower-case one. Node
        # reads them only with NODE_USE_ENV_PROXY, and Playwright's browsers
        # only its own two.
        for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
            environment[name] = PROXY_URL
        environment |= {
            "no_proxy": NO_PROXY,
            "NO_PROXY": NO_PROXY,
            "NODE_USE_ENV_PROXY": "1",
            "PLAYWRIGHT_MCP_PROXY_SERVER": PROXY_URL,
            "PLAYWRIGHT_MCP_PROXY_BYPASS": "localhost,127.0.0.1,::1",
            "TOKENCRATE_EGRESS_PROXY": PROXY_URL,
        }
    if session.access == "report":
        environment["TOKENCRATE_EGRESS_REPORT"] = "1"
    if any(copy.target == keyfiles.CLOUD_KEYS_MOUNT_TARGET for copy in session.copies):
        # The entrypoint then refuses to start without the copy.
        environment["TOKENCRATE_CLOUD"] = "1"
    if session.ports:
        # For the note that tells the model which ports the host reaches.
        environment["TOKENCRATE_PUBLISH"] = ",".join(f"{outside}:{inside}" for outside, inside in session.ports)
    return tuple(environment.items())


def _shim(settings: Settings, session: Session) -> list[str]:
    """The shim's specs: what the session reaches on its loopback, then the
    ports of its own that the host reaches."""
    specs = []
    if settings.model_server:
        specs.append(f"in:{MODEL_PORT}={MODEL_SOCKET}")
    if session.judge:
        specs.append(f"in:{JUDGE_PORT}={JUDGE_SOCKET}")
    if session.proxied:
        specs.append(f"in:{allowlists.FORWARD_PORT}={PROXY_SOCKET}")
    served = [session.ui.ui.port] if session.ui else []
    served += [inside for _, inside in session.ports]
    return specs + [f"out:{_published_socket(port)}={port}" for port in served]


# --- A session's helpers ----------------------------------------------------


def proxy(host: Host, settings: Settings, session: Session) -> Container:
    """The one route out of a filtered or report session: Squid with that
    session's allowlist, offered on a socket only that session mounts."""
    egress = f"{ETC}/egress"
    return _helper(
        name=f"tokencrate-proxy-{session.id}",
        role="proxy",
        image=images.session_proxy(settings).name,
        entrypoint="/bin/bash",
        command=(f"{egress}/proxy-start.sh", f"out:{PROXY_SOCKET}={allowlists.FORWARD_PORT}"),
        network="out",
        sysctls=(ROUTES_NOTHING,),
        mounts=(
            _sockets("proxy", session_volumes(host, session)["proxy"], read_only=False),
            Mount(str(settings.root / "services" / "egress"), egress),
            Mount(str(session_directory(settings, session.id)), f"{ETC}/egress-session"),
            Mount(str(session.log), "/var/log/tokencrate/egress.jsonl", read_only=False),
            _script(settings, "shim.js"),
        ),
        labels=_labels(session),
    )


def publisher(host: Host, settings: Settings, session: Session) -> Container:
    """The ports of `--publish` on the host's loopback, as plain TCP. It
    listens on the session's port numbers, which the engine's port table
    then shows, so it needs the low ones too."""
    return _publisher(
        settings,
        name=f"tokencrate-publish-{session.id}",
        role="publish",
        script="shim.js",
        arguments=tuple(f"pub:{inside}={_published_socket(inside)}" for _, inside in session.ports),
        sockets=_sockets("in", session_volumes(host, session)["in"]),
        ports=session.ports,
        labels=_labels(session),
        sysctls=(ROUTES_NOTHING, ANY_PORT),
    )


def ui_forwarder(host: Host, settings: Settings, session: Session, host_port: int) -> Container:
    """A browser UI's port on the host's loopback. Unlike a publisher it
    reads HTTP, and refuses what another site's page sends."""
    return _publisher(
        settings,
        name=f"tokencrate-ui-forward-{session.ui.name}",
        role="ui-forward",
        script="ui-forward.js",
        arguments=(_published_socket(session.ui.ui.port), str(SERVICE_PORT), str(host_port)),
        sockets=_sockets("in", session_volumes(host, session)["in"]),
        ports=((host_port, SERVICE_PORT),),
        labels=_labels(session),
    )


def _publisher(
    settings: Settings,
    *,
    script: str,
    arguments: tuple[str, ...],
    sockets: Mount,
    sysctls: tuple[str, ...] = (ROUTES_NOTHING,),
    **fields,
) -> Container:
    """A container that offers sockets on host ports with one script. It
    mounts the one directory it reads, so what it can reach is what it
    publishes."""
    return _helper(
        image=images.node(settings),
        built=False,
        # SIGUSR1 would open Node's debugger on the container's loopback.
        command=("node", "--disable-sigusr1", f"{ETC}/{script}", *arguments),
        network="publish",
        sysctls=sysctls,
        mounts=(sockets, _script(settings, script)),
        **fields,
    )


def _helper(**fields) -> Container:
    """What publishers and proxies share. None runs code of a session."""
    return Container(
        environment=(("HOME", "/tmp"),),
        tmpfs=(Tmpfs("/tmp", "16m"),),
        # Room for Node's threads and, in the proxy, Squid and its script.
        pids_limit=64,
        # No limit: reaching one would cut every connection it carries.
        memory="",
        seccomp=ENGINE_SECCOMP,
        **fields,
    )


def _name_files(settings: Settings) -> tuple[Mount, ...]:
    """For every container without a network. The engine's own two files
    would tell it the host's address and nameservers."""
    shipped = settings.root / "services" / "agents"
    return tuple(Mount(str(shipped / name), f"/etc/{name}") for name in ("hosts", "resolv.conf"))


def _script(settings: Settings, name: str) -> Mount:
    """From the checkout rather than an image, so that the script and the
    arguments written here always match."""
    return Mount(str(settings.root / "services" / "agents" / name), f"{ETC}/{name}")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
