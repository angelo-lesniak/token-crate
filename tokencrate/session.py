"""What one agent container start is made of.

`agents` opens a terminal session, `uis` starts a browser UI, and
`smoke --agent` runs the containment check; all three mount the same
project, use the same per-project home, pass the same pre-flight, and run
the image the selected features render. `plan` is the one pre-flight:
it checks the keys file, resolves the profile and the home, prepares the
mounts, renders the image's Dockerfile, and warns once, and returns a
`Launch` whose `build` makes the images (`images`) and whose `run` is the
only way a start reaches Compose. Every `run`
names its container, stops it on any unwind, and carries the Compose profiles,
the access, the key copies (`Launch.copies`), and the GPU render node a
feature asks for (`render_node`) of the plan; a caller chooses only the
command, whether to detach, and the terminal. Every terminal start, and
a browser UI's with an allowlist (`--egress <lists>`, `--egress report`),
runs inside `Launch.session`: its own network, shared only with its
session proxy and port forwarder; the proxy relays the model services to
a terminal session and forwards to the allowed hosts (`allowlists`). The
cloud keys file is read only for a `--cloud` start, which gets a copy of
the lines its allowlists name (`keyfiles.session_cloud_keys`); the Git
tokens file only for a start whose allowlists admit a host with a token
line, which gets a copy of those lines alone. Each copy is written into
the session's private directory and mounted into its agent container
alone (`keyfiles`).
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from . import TokenCrateError, allowlists, devices, features, images, keyfiles, profiles, runtime, skills, warn
from .agenthome import GLOBAL_MEMORY, MEMORY_DIRECTORY, agent_home_name, persistent_directories
from .devices import DRI_DIRECTORY, DRM_CLASS
from .engine import Engine
from .env import CLOUD_ONLY_HINT, Settings

# The keys need a route out; which one is the user's to name. One constant,
# so the answer to whether --cloud alone should mean an allowlist changes
# one place.
CLOUD_NEEDS_EGRESS = (
    "--cloud needs a route out: name the provider's allowlist (--cloud anthropic), every host, logged "
    "(--cloud report), or the hosts with --egress (--cloud --egress anthropic,pypi)"
)
# LLM_MODEL_SERVER=false: no profile is served, so a session's model is a
# cloud model of the keys file.
NO_MODEL_SERVER = "LLM_MODEL_SERVER is false"
PROFILE_NEEDS_MODEL_SERVER = f"--profile names a local profile, and {NO_MODEL_SERVER}; omit it"
UNSAFE_PATH_CHARACTERS = set(" \t\n,:$\"'")
# Where `--cloud` mounts the session's copy of the keys file, read-only;
# the entrypoint exports its lines and refuses to start without it when
# the start asked for it (TOKENCRATE_CLOUD).
KEYS_MOUNT_TARGET = keyfiles.CLOUD_KEYS_MOUNT_TARGET
MEMORY_MOUNT_TARGET = f"/home/agent/{MEMORY_DIRECTORY}"
# The ports the session proxy relays the model services on, each to one
# service (`allowlists.Relay`); the agent reaches them at the proxy's
# address, so llama keeps its usual port.
RELAY_PORTS = {"llama": 8080, "judge": 8081}
# The accesses whose session proxy is the session's forward proxy.
FORWARDING = ("filtered", "report")
# How long a start waits for the session proxy to listen.
PROXY_START_TIMEOUT = 20
# Squid's line for each listener it opened (cache_log on stderr).
ACCEPTING_RE = re.compile(r"Accepting (?:reverse-proxy )?HTTP Socket connections at \S+ local=\S*:(\d+)")
# Who else a filtered or report UI shares a network with, a line of its
# allowlist block (`allowlists.start_lines`). A terminal session shares
# its network with its own proxy alone.
FILTERED_UI = (
    "the other browser UIs share the ui network, and a process in this UI can reach their daemons: it is only "
    "as filtered as the least filtered UI beside it"
)
# An offline terminal session reaches only its relay; with nothing to
# relay it would reach nothing.
OFFLINE_NEEDS_MODEL_SERVER = (
    f"an offline session reaches only the local model, through its relay, and {NO_MODEL_SERVER}: name the "
    "provider's allowlist (agent: --cloud <allowlist>; smoke --agent: --egress <allowlist>)"
)


def cloud_keys_file(settings: Settings, project: Path) -> Path:
    """The file a `--cloud` start's copy comes from (`session_copies`),
    with the checks of `checked_key_file`."""
    path = settings.cloud_keys_file
    if not os.path.exists(path):
        raise TokenCrateError(
            f"no cloud keys file at {path}; write one NAME=value line per provider key there "
            "(.env.example describes it), or set LLM_CLOUD_KEYS_FILE"
        )
    return checked_key_file(settings, project, path, "the cloud keys file")


def git_tokens_file(settings: Settings, project: Path) -> Path | None:
    """The Git tokens file (LLM_GIT_TOKENS_FILE) with the cloud keys
    file's checks, or None when there is none."""
    path = settings.git_tokens_file
    return checked_key_file(settings, project, path, "the Git tokens file") if os.path.exists(path) else None


def checked_key_file(settings: Settings, project: Path, path: Path, label: str) -> Path:
    """A key file as a start may use it: a regular file whose path a `-v`
    argument can carry, outside the project and every directory an agent
    container or an image build reads, since those would carry it into
    every session. That only its owner may open it is checked on the file
    `keyfiles.read_lines` opens, when the start reads its lines."""
    try:
        info = os.stat(path)
    except OSError as error:
        raise TokenCrateError(f"{label} could not be read: {path} ({error.strerror})") from None
    if not stat.S_ISREG(info.st_mode):
        raise TokenCrateError(f"{label} is not a regular file: {path}")
    if ":" in str(path) or "," in str(path):
        raise TokenCrateError(f"{label} path contains ':' or ',', which a mount cannot carry: {path}")
    places = [("the project", project)] + [(p.label, p.path) for p in settings.storage if p.refuses_keys]
    for place, directory in places:
        if path.is_relative_to(directory):
            raise TokenCrateError(f"{label} lies inside {place} ({directory}), which agent containers read; move it")
    return path


def session_copies(
    settings: Settings, project: Path, policy: allowlists.Policy | None, keys: Path | None = None
) -> tuple[keyfiles.SessionKeys, ...]:
    """The key copies a start's agent container gets: with `keys` (the
    checked cloud keys file of a `--cloud` start, which always has a
    policy) the cloud key lines of its allowlists
    (`keyfiles.session_cloud_keys`), possibly none; the Git token lines of
    the hosts its allowlists admit (`keyfiles.session_git_tokens`). The
    Git tokens file is checked and read only for a filtered start; without
    the file or a matching line there is no copy of it."""
    copies = (keyfiles.session_cloud_keys(keys, policy),) if keys and policy else ()
    if policy is None or policy.mode != "filtered" or not policy.hosts:
        return copies
    path = git_tokens_file(settings, project)
    lines = keyfiles.session_git_tokens(path, policy) if path else ()
    if not lines:
        return copies
    return (*copies, keyfiles.SessionKeys("git-tokens", keyfiles.GIT_TOKENS_MOUNT_TARGET, lines))


def run_arguments(keys: Path | None) -> tuple[str, ...]:
    """The `run` argument of a `--cloud` start: the entrypoint then needs
    the copy of the keys file mounted (`Launch.copies`)."""
    return ("-e", "TOKENCRATE_CLOUD=1") if keys else ()


def warn_about(access: str, keys: Path | None, memory: str = "", copies: tuple[keyfiles.SessionKeys, ...] = ()) -> None:
    """What a start with a route out, with the keys file, or with Git
    tokens gives away. The allowlist of a filtered start is printed when
    its proxy starts (`allowlists.start_lines`)."""
    egress = access != "offline"
    if tokens := [name for copy in copies if copy.target == keyfiles.GIT_TOKENS_MOUNT_TARGET for name in copy.names]:
        warn(
            f"this session gets the Git tokens {', '.join(tokens)} for Git over HTTPS: every process in the "
            "session can read them and send them to any host its allowlist admits."
        )
    if keys:
        names = [name for copy in copies if copy.target == KEYS_MOUNT_TARGET for name in copy.names]
        if names or access == "report":
            # Report mode reaches every host, so it gets every line.
            given = "every line" if access == "report" else f"the lines {', '.join(names)}"
            warn(
                f"this session gets {given} of {keys}: prompts, file contents, and the conversation so far go "
                "to a cloud model you pick, and every process in the session can read those keys."
            )
        else:
            warn(
                f"this session gets no line of {keys}: its allowlists name no variable that the file sets "
                "(allowlists list prints each list's --cloud keys)."
            )
    if keys and memory:
        warn(
            f"the notes the {memory} memory puts in a prompt go to the cloud model with each request, and what "
            "this session writes there reaches later sessions."
        )
    if egress and memory == "global":
        warn(
            "the global memory store holds every project's notes, and this session has a route out: "
            "a process in it can send them off this machine."
        )


def service_address(engine: Engine, service: str, network: str) -> str:
    """The IPv4 address of the one running container of a service on one
    network of this project, else empty."""
    ids = engine.container_ids(service)
    if len(ids) != 1:
        return ""
    address = engine.network_address(ids[0], network)
    try:
        ipaddress.IPv4Address(address)
    except ValueError:
        return ""
    return address


def model_address(engine: Engine, service: str, network: str) -> str:
    """The IPv4 address at which a running model service (llama, judge)
    answers on one network, else empty: its own on an internal network,
    and on the default network, where it does not sit, its forwarder's
    (`runtime.FORWARDERS`)."""
    if network != "default":
        return service_address(engine, service, network)
    return service_address(engine, runtime.FORWARDERS[service], network) if engine.container_ids(service) else ""


def llama_address(engine: Engine, network: str) -> str:
    """The model server's address on the network a session proxy shares
    with it (`model_address`), which the proxy relays to."""
    engine.running_llama_id()
    address = model_address(engine, "llama", network)
    if not address:
        raise TokenCrateError(
            f"the llama service has no IPv4 address on the {network} network (run: bash bin/tokencrate up)"
        )
    return address


def resolve_project_directory(settings: Settings, requested: str) -> Path:
    """The project directory is mounted at the same absolute path inside the
    container, so file paths in agent output match the host. It must be a real
    directory below the user's home or an explicitly allowed root."""
    if not os.path.isdir(requested):
        raise TokenCrateError(
            f"project directory does not exist: {requested} (create it first; --dir mounts an existing directory)"
        )
    resolved = Path(os.path.realpath(requested))
    home_value = settings.environ.get("HOME", "")
    home = Path(os.path.realpath(home_value)) if home_value else None
    if resolved == Path("/"):
        raise TokenCrateError("refusing to mount the root filesystem as a project")
    if home is not None and resolved == home:
        raise TokenCrateError(
            "refusing to mount your whole home directory as a project; choose a project directory below it"
        )
    if UNSAFE_PATH_CHARACTERS & set(str(resolved)):
        raise TokenCrateError(f"project path contains characters that Compose mounts cannot express safely: {resolved}")
    try:
        str(resolved).encode()
    except UnicodeEncodeError:
        shown = str(resolved).encode("utf-8", "backslashreplace").decode()
        raise TokenCrateError(f"project path is not valid UTF-8: {shown}") from None
    # The checkout (with .env), the storage directories, and the keys file
    # are what the next start trusts; a project must not contain them or
    # lie inside them.
    for place in settings.storage:
        if place.refuses_projects and (resolved.is_relative_to(place.path) or place.path.is_relative_to(resolved)):
            raise TokenCrateError(
                f"refusing a project that contains or lies inside {place.label}: {place.path} "
                "(the project is the working directory unless --dir names one)"
            )
    roots: list[Path] = [home] if home is not None else []
    for entry in settings.get("LLM_PROJECT_ROOTS").split(":"):
        if not entry:
            continue
        if not entry.startswith("/"):
            raise TokenCrateError(f"LLM_PROJECT_ROOTS entries must be absolute paths: {entry}")
        if os.path.isdir(entry):
            roots.append(Path(os.path.realpath(entry)))
    # A root is where projects live, not a project (the home directory was
    # refused above); a root below another root is still a root.
    if resolved in roots:
        raise TokenCrateError(
            f"refusing to mount an LLM_PROJECT_ROOTS entry as a project: {resolved} (choose a directory below it)"
        )
    if not any(resolved.is_relative_to(root) for root in roots):
        raise TokenCrateError(f"project directory is outside your home directory and LLM_PROJECT_ROOTS: {resolved}")
    # Git metadata outside the mount: a `.git` file (a linked worktree or a
    # submodule), a `.git` link, a `commondir` (a worktree's main
    # repository), or a repository above the project. The file's contents
    # are not parsed; what it points at lies outside the mount by
    # construction. The walk ends at the home directory or a project root,
    # whichever comes first: a repository that manages the home (dotfiles)
    # owns no project below it.
    for directory in (resolved, *resolved.parents):
        if directory in roots:
            break
        git_dir = directory / ".git"
        if (
            git_dir.is_symlink()
            or git_dir.is_file()
            or (git_dir / "commondir").is_file()
            or (directory != resolved and git_dir.is_dir())
        ):
            raise TokenCrateError(
                f"Git metadata lies outside the project mount ({git_dir}); choose the repository root "
                "or a standalone clone instead of a linked worktree or submodule"
            )
        if git_dir.is_dir():
            break
    parts = resolved.parts
    if len(parts) > 3 and parts[1] == "mnt" and len(parts[2]) == 1 and parts[2].isalpha():
        warn(
            f"{resolved} is on a Windows drive mount; expect slow file access, foreign ownership, and CRLF line endings"
        )
    return resolved


def agent_home_directory(settings: Settings, agent: str, project_dir: Path) -> Path:
    """One host state directory per agent and project; only the selected
    transcript and UI subdirectories are mounted into containers."""
    return settings.agents_dir / agent / agent_home_name(project_dir)


@dataclass(frozen=True)
class SkillRequest:
    """The skills a start asked for: `--skills` and `--skill-sets`, each
    None when not given. Either flag replaces both settings, so what was
    typed loads, plus the skills the selected features name."""

    skills: str | None = None
    skill_sets: str | None = None

    def values(self, settings: Settings) -> tuple[str, str]:
        if self.skills is None and self.skill_sets is None:
            return settings.get("LLM_SKILLS"), settings.get("LLM_SKILL_SETS")
        return self.skills or "", self.skill_sets or ""


def resolve_skills(
    settings: Settings, request: SkillRequest, selected: list[features.Feature] | None = None
) -> skills.Selection:
    """The resolved selection, without the network: every name known, every
    skill-set member, skill of a selected feature, and required skill
    added, no two skills with one name."""
    skills_value, sets_value = request.values(settings)
    selection = skills.resolve(
        skills.catalog(settings.config_dir),
        skills.skill_sets(settings.root),
        skills.local_skills(settings.local_skills_dir),
        skills_value,
        sets_value,
        {entry.name: entry.skills for entry in selected or []},
    )
    skills.check_private(selection, settings.local_skills_dir)
    if selection.by_feature:
        shown = ", ".join(f"{reference} ({feature})" for reference, feature in selection.by_feature)
        print(f"Skills the features select: {shown}", flush=True)
    if selection.added:
        print(f"Skills required by the selection: {', '.join(selection.added)}", flush=True)
    return selection


def require_session_ready(
    settings: Settings,
    engine: Engine,
    configuration: profiles.Configuration,
    profile: str,
    request: SkillRequest | None = None,
    selected: list[features.Feature] | None = None,
) -> skills.Selection:
    """What every agent container needs before it starts: a profile the
    running llama service knows, a skill selection that resolves (with the
    skills of the `selected` features), the llama service itself, and
    internal networks that carry no host address. With LLM_MODEL_SERVER
    false there is no profile and no llama service to check."""
    if settings.model_server:
        configuration.require(profile)
        if profile not in profiles.rendered_model_ids(settings.build_dir):
            raise TokenCrateError(
                f"profile {profile} is not rendered as loadable; fetch its weights "
                f"(bash bin/tokencrate weights fetch {configuration.find(profile).weights}) "
                f"and run: bash bin/tokencrate up; or, {CLOUD_ONLY_HINT}"
            )
    selection = resolve_skills(settings, request or SkillRequest(), selected)
    if settings.model_server:
        if not engine.llama_container_ids():
            raise TokenCrateError(
                f"the llama container is not running (run: bash bin/tokencrate up); or, {CLOUD_ONLY_HINT}"
            )
        container_id = engine.running_llama_id()
        digest = engine.command(
            "inspect", "--format", '{{index .Config.Labels "io.tokencrate.config-sha256"}}', container_id, capture=True
        ).stdout.strip()
        if digest != runtime.config_digest(settings):
            raise TokenCrateError(
                "the running llama configuration differs from the rendered files; run: bash bin/tokencrate up"
            )
    runtime.require_isolated_networks(engine)
    return selection


def chosen_profile(settings: Settings, profile: str) -> str:
    """`--profile`, else LLM_DEFAULT_PROFILE; a command that acts on a profile
    needs one of the two."""
    profile = profile or settings.default_profile
    if not profile:
        raise TokenCrateError("no profile selected; set LLM_DEFAULT_PROFILE in .env or pass --profile")
    return profile


def symlink_in_path(path: Path) -> Path | None:
    return next((part for part in (*reversed(path.parents), path) if part.is_symlink()), None)


def make_bind_source(path: Path) -> None:
    """Create a retained bind source as the caller, without following links."""
    if link := symlink_in_path(path):
        raise TokenCrateError(f"{link} is a symbolic link; the agent home must contain real paths (move it aside)")
    if path.exists() and not path.is_dir():
        raise TokenCrateError(f"{path} is not a directory; move it aside")
    path.mkdir(parents=True, exist_ok=True)


def prepare_mountpoints(home: Path, agent: str, state: str | None = None) -> None:
    """Create the retained bind sources; nothing else in the host home is
    mounted or touched. The home is created with mode 0700 as hygiene;
    the host user's own accounts are not a boundary (SECURITY.md)."""
    for relative in persistent_directories(agent, state):
        make_bind_source(home / relative)
    home.chmod(0o700)


def memory_arguments(settings: Settings, home: Path, scope: str) -> tuple[str, ...]:
    """The `run` arguments of `agent pi --memory <scope>`: the pi-memory
    store bound from the project's home, or for `global` the one store of
    every project (mode 0700, hygiene)."""
    store = home / MEMORY_DIRECTORY if scope == "project" else settings.agents_dir / "pi" / GLOBAL_MEMORY
    make_bind_source(store)
    store.chmod(0o700)
    return ("-v", f"{store}:{MEMORY_MOUNT_TARGET}")


def render_node(selected: list[features.Feature], drm: Path = DRM_CLASS, dri: Path = DRI_DIRECTORY) -> str:
    """The GPU render node a selected entry asks for (`render_node`), else
    empty: the one node of that vendor (devices.vendor_render_node)."""
    asking = {entry.name: entry.render_node for entry in selected if entry.render_node}
    if not asking:
        return ""
    # RENDER_NODE_VENDORS has one vendor; a second one needs a node per vendor here.
    (brand,) = set(asking.values())
    return devices.vendor_render_node(brand, ", ".join(sorted(asking)), drm, dri)


def selected_features(settings: Settings, feature_names: str | None) -> list[features.Feature]:
    return features.select(settings.root, settings.get("LLM_FEATURES") if feature_names is None else feature_names)


def render_image(settings: Settings, selected: list[features.Feature]) -> dict[str, str]:
    """The pi image is rendered from the selected features; its tag names
    the selection, and the container gets the process limit the selection
    needs."""
    tag = features.render(settings.root, settings.build_dir, selected)
    names = ", ".join(entry.name for entry in selected if entry.kind == "feature") or "none"
    shown = "".join(f"; UI: {entry.name}" for entry in selected if entry.kind == "ui")
    print(f"Features: {names}{shown} (image tag suffix {tag}).", flush=True)
    return {"TOKENCRATE_FEATURES_TAG": tag, "TOKENCRATE_AGENT_PIDS_LIMIT": str(features.pids_limit(selected))}


def session_variables(project: Path, home: Path, profile: str) -> dict[str, str]:
    """The variables every agent container start hands Compose."""
    return {
        "LLM_AGENT_PROJECT_DIR": str(project),
        "TOKENCRATE_AGENT_HOME": str(home),
        "TOKENCRATE_PROFILE": profile,
    }


def prepare(
    settings: Settings,
    engine: Engine,
    configuration: profiles.Configuration,
    agent: str,
    profile: str,
    project: Path,
    home: Path,
    *,
    selected: list[features.Feature] | None = None,
    ui: features.Feature | None = None,
    request: SkillRequest | None = None,
) -> dict[str, str]:
    """The pre-flight every start shares (a profile the running service
    knows, the skills, the llama service), the skills it lacks, fetched
    now, the directories its mounts need, with LLM_MODEL_SERVER false
    pi's model list without the local provider, the image its features
    render, and the variables those add up to. `selected` is the pi selection; with `ui`, the
    start is that browser UI, whose state directory is mounted
    too."""
    selection = require_session_ready(settings, engine, configuration, profile, request, selected)
    if not settings.model_server:
        profiles.render_without_models(settings.build_dir)
    skills.ensure(skills.catalog(settings.config_dir), selection, settings.skills_dir)
    prepare_mountpoints(home, agent, ui.ui.state if ui is not None else None)
    settings.local_skills_dir.mkdir(parents=True, exist_ok=True)
    variables = session_variables(project, home, profile)
    variables["TOKENCRATE_SKILLS"] = selection.value
    model_list = profiles.PI_MODEL_LIST if settings.model_server else profiles.PI_CLOUD_ONLY_LIST
    variables["TOKENCRATE_PI_MODEL_LIST"] = model_list.name
    variables.update(render_image(settings, selected or []))
    return variables


def stop_container(engine: Engine, name: str) -> None:
    """Stop the named container; a `--rm` run is then removed. The Compose
    client is gone with the wrapper's exception, but the provider it
    started may still be creating the container, so the name is tried
    again for a few seconds."""
    deadline = time.monotonic() + 5
    while engine.command("stop", "--time", "5", name, capture=True, check=False).returncode:
        if time.monotonic() >= deadline:
            return
        time.sleep(0.5)


class SessionNames(NamedTuple):
    rest: str
    network: str
    container: str
    directory: Path


def session_names(build_dir: Path, name: str) -> SessionNames:
    """What belongs to the session of the start whose container is
    `name`: the rest of the name (its proxy log's), its network, its
    proxy container, and its rendered configuration."""
    rest = name.removeprefix("tokencrate-")
    return SessionNames(rest, f"session-{rest}", f"tokencrate-proxy-{rest}", build_dir / "sessions" / rest)


@dataclass(frozen=True)
class SessionProxy:
    """The session of one start (`Launch.session`): its proxy container
    and its address, the session network as the engine names it, and that
    network's gateway."""

    container: str
    network_name: str
    address: str
    gateway: str


def create_log(path: Path) -> None:
    """The proxy's log file (mode 0600 in directories of mode 0700, as
    hygiene); a later session appends."""
    for directory in (path.parent.parent, path.parent):
        make_bind_source(directory)
        directory.chmod(0o700)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600))


def wait_for_proxy(engine: Engine, container: str, ports: set[int]) -> None:
    """Return once Squid listens on every port; refuse with its last log
    lines when it stops or the wait ends first."""

    def output() -> str:
        result = engine.command("logs", container, capture=True, check=False)
        return (result.stdout or "") + (result.stderr or "")

    try:
        for _ in runtime.poll(
            lambda: engine.container_state(container),
            PROXY_START_TIMEOUT,
            stopped=f"the session proxy {container} is {{state}} before it listened",
            timed_out=f"the session proxy {container} did not listen within {PROXY_START_TIMEOUT}s",
        ):
            if ports <= {int(port) for port in ACCEPTING_RE.findall(output())}:
                return
    except TokenCrateError as error:
        tail = "\n".join(output().strip().splitlines()[-5:])
        raise TokenCrateError(f"{error}; its last log lines:\n{tail}") from None


@dataclass(frozen=True)
class Launch:
    """One planned agent container start: the service and Compose profiles, the
    mounted project and home, the access, the keys file its cloud key copy
    comes from, and the variables every Compose call of the start carries."""

    agent: str
    service: str
    compose_profiles: tuple[str, ...]
    project: Path
    home: Path
    profile: str
    # offline, filtered, or report (`allowlists.Policy.mode`).
    access: str
    keys: Path | None
    variables: dict[str, str]
    # The `run` arguments of `--memory` (`memory_arguments`).
    memory: tuple[str, ...] = ()
    # The GPU render node the selection asks for (`render_node`); it adds
    # the render-node overlay, and the render-group one for a node not
    # everyone may open.
    render_node: str = ""
    # A filtered or report start's hosts.
    policy: allowlists.Policy | None = None
    # Whether the start runs on a session network of its own
    # (`Launch.session`): every terminal start, and a filtered or report UI.
    proxied: bool = False
    # What the session proxy relays to a terminal session.
    relays: tuple[allowlists.Relay, ...] = ()
    # Who else a filtered or report UI shares a network with
    # (FILTERED_UI), printed with its allowlist.
    peers: str = ""
    # The build directory (`session_names`) and the start's directory of
    # proxy logs.
    build_dir: Path = Path()
    logs: Path = Path()
    # The key copies of a proxied start (`session_copies`), written into
    # its session's private directory and mounted into its container.
    copies: tuple[keyfiles.SessionKeys, ...] = ()

    @property
    def forwarding(self) -> bool:
        """Whether the session proxy is the session's forward proxy."""
        return self.access in FORWARDING

    @property
    def proxy_ports(self) -> set[int]:
        """The ports the session proxy listens on."""
        return {relay.port for relay in self.relays} | ({allowlists.FORWARD_PORT} if self.forwarding else set())

    def log(self, name: str) -> Path | None:
        """The proxy log of the start named `name`; None for a start whose
        session proxy is no forward proxy, which writes none."""
        if not (self.proxied and self.forwarding):
            return None
        return self.logs / f"{session_names(self.build_dir, name).rest}.jsonl"

    def network(self, name: str) -> str:
        """The network a port forwarder joins to reach the container `name`
        of this start (`publish.start`): its session network, which every
        terminal session has, otherwise `ui` for an offline browser UI. The
        forwarder has a route out, so it joins no other."""
        if self.proxied:
            return session_names(self.build_dir, name).network
        return "ui"

    def build(self, engine: Engine) -> None:
        """The image of the start's feature selection, and the session
        proxy's when the start runs one, unless the engine has them from
        the same inputs (`images.build`)."""
        images.build(engine, images.agent(engine.settings, self.variables["TOKENCRATE_FEATURES_TAG"]))
        if self.proxied:
            images.build(engine, images.session_proxy(engine.settings))

    @contextlib.contextmanager
    def session(self, engine: Engine, name: str, *, keep: bool = False):
        """The session network and proxy of the start named `name`, or None
        for a start without them. The network is internal. The proxy
        forwards (filtered, report), relays (`relays`), or both; it is
        refused unless it listens on every port and its bridge passes
        `runtime.require_isolated_bridge`. The start's key copies
        (`copies`) are written, once the network exists, into the private
        directory beside the configuration, which the proxy does not mount. When the start ends, the
        container `name`, the proxy, the network, the configuration, and the
        copies go (`end_session`); after the yield, `keep` leaves them for a
        detached UI, whose `ui stop` and replacement remove them. A
        failure before the yield always removes them."""
        if not self.proxied:
            yield None
            return
        names = session_names(self.build_dir, name)
        log = self.log(name)
        containers = [{"Id": name}, {"Id": names.container}]
        reached = False
        try:
            shutil.rmtree(names.directory, ignore_errors=True)
            names.directory.mkdir(parents=True)
            engine.create_network(names.network)
            # After the network: a wrapper killed from here on leaves a
            # network that `stale.sweep` finds, and it removes the copies.
            keyfiles.write_copies(keyfiles.private_directory(names.directory), self.copies)
            self.start_proxy(engine, names, log)
            runtime.require_isolated_bridge(
                engine, names.network, engine.network_document(names.network) or {}, strict=True
            )
            wait_for_proxy(engine, names.container, self.proxy_ports)
            address = engine.network_address(names.container, names.network)
            if not address:
                raise TokenCrateError(f"the session proxy {names.container} has no IPv4 address on its session network")
            proxy = SessionProxy(
                names.container,
                f"{engine.settings.project_name}_{names.network}",
                address,
                engine.network_gateway(names.network),
            )
            reached = True
            yield proxy
        except BaseException:
            if not (keep and reached):
                # The failure is what the user needs; a cleanup step that
                # fails too is a line after it.
                try:
                    end_session(engine, names.network, containers, names.directory)
                except TokenCrateError as error:
                    warn(str(error))
            raise
        if not keep:
            end_session(engine, names.network, containers, names.directory)

    def start_proxy(self, engine: Engine, names: SessionNames, log: Path | None) -> None:
        """The session proxy's configuration, its log with the lines the
        start prints about it, and the container. A failed or interrupted
        start is stopped by name, as `run` stops the agent."""
        conf = allowlists.session_conf(
            self.policy if log else None, engine.network_subnets(names.network), list(self.relays)
        )
        (names.directory / "session.conf").write_text(conf, encoding="utf-8")
        if log is not None:
            create_log(log)
            lines, warnings = allowlists.start_lines(self.policy, log, self.peers)
            for line in lines:
                print(line, flush=True)
            for message in warnings:
                warn(message)
        offline = self.access == "offline"
        # An offline relay names its peers, so it holds no address to go
        # stale (`runtime.warn_about_stale_relays`).
        llama = "" if offline else next((relay.host for relay in self.relays if relay.name == "llama"), "")
        try:
            engine.compose(
                "run",
                "--detach",
                "--no-deps",
                "-T",
                "--name",
                names.container,
                "session-proxy",
                compose_profiles=("session-proxy",),
                overlays=("session-proxy",) + (("session-proxy-offline",) if offline else ()),
                **{
                    **self.variables,
                    "TOKENCRATE_SESSION_NETWORK": f"{engine.settings.project_name}_{names.network}",
                    "TOKENCRATE_SESSION_DIR": str(names.directory),
                    "TOKENCRATE_LLAMA_ADDRESS": llama,
                    # Empty for a relay alone, whose configuration writes no log.
                    "TOKENCRATE_PROXY_LOG": str(log) if log else "",
                },
            )
        except BaseException:
            stop_container(engine, names.container)
            raise

    def run(
        self,
        engine: Engine,
        name: str,
        *options: str,
        proxy: SessionProxy | None = None,
        command: tuple[str, ...] = (),
        detach: bool = False,
        tty: bool = False,
        no_deps: bool = False,
    ) -> subprocess.CompletedProcess:
        """The container, started under `name` with the plan's Compose profiles,
        access, keys mount, and service addresses, so no start can leave
        one out; a proxied start (`proxied`) needs the `proxy` of its
        `session`. `command`
        replaces the image command. Compose gets `-T` and attaches no
        terminal unless the caller has one to give (`tty`); a terminal on
        stdin that is not the caller's to give (a job under `timeout`, a
        background job) is replaced by /dev/null, because the engine would
        otherwise read it and stop the job with SIGTTIN. A pipe on stdin
        still reaches the agent. A detached start must succeed, so it
        raises; a foreground run returns what ran, with its status. The
        container is stopped on any unwind of the start: the Compose
        client is gone with the wrapper's exception, the container is
        not."""
        overlays, variables, arguments = self.placement(proxy)
        if self.copies:
            if not self.proxied:
                raise TokenCrateError("a start with key copies runs inside Launch.session")
            private = keyfiles.private_directory(session_names(self.build_dir, name).directory)
            arguments += keyfiles.mount_arguments(private, self.copies)
        try:
            return engine.compose(
                "run",
                "--detach" if detach else "--rm",
                *(("--no-deps",) if no_deps else ()),
                *(() if tty else ("-T",)),
                *options,
                "--name",
                name,
                *run_arguments(self.keys),
                *self.memory,
                *arguments,
                self.service,
                *command,
                compose_profiles=self.compose_profiles,
                overlays=overlays,
                render_node=self.render_node,
                check=detach,
                stdin=subprocess.DEVNULL if not tty and sys.stdin.isatty() else None,
                **variables,
            )
        except BaseException:
            stop_container(engine, name)
            raise

    def placement(self, proxy: SessionProxy | None) -> tuple[tuple[str, ...], dict[str, str], tuple[str, ...]]:
        """The agent overlays in order, the variables, and the `run`
        arguments of the start's networks: the session network
        (agent-session) with the proxy variables (agent-filtered), and the
        model services on the relay (agent-llama, the judge's URL) when
        there is one."""
        if self.proxied and proxy is None:
            raise TokenCrateError("a start with a session proxy runs inside Launch.session")
        overlays: list[str] = []
        variables = dict(self.variables)
        arguments: tuple[str, ...] = ()
        llama = judge = ""
        if proxy is not None:
            overlays.append("agent-session")
            variables["TOKENCRATE_SESSION_NETWORK"] = proxy.network_name
            if self.forwarding:
                overlays.append("agent-filtered")
                variables["TOKENCRATE_EGRESS_PROXY"] = f"http://{proxy.container}:{allowlists.FORWARD_PORT}"
                variables["TOKENCRATE_PROXY_ADDRESS"] = proxy.address
            if self.access == "report":
                arguments += ("-e", "TOKENCRATE_EGRESS_REPORT=1")
            relayed = {relay.name for relay in self.relays}
            llama = proxy.address if "llama" in relayed else ""
            judge = f"http://{proxy.address}:{RELAY_PORTS['judge']}" if "judge" in relayed else ""
        if llama:
            overlays.append("agent-llama")
            variables["TOKENCRATE_LLAMA_ADDRESS"] = llama
        if judge:
            arguments += ("-e", f"TOKENCRATE_JUDGE_URL={judge}")
        return tuple(overlays), variables, arguments


def end_session(engine: Engine, network: str, containers: list[dict], directory: Path, *, network_id: str = "") -> None:
    """Remove a session's containers (`Engine.remove_containers`), then its
    network, which the engine refuses while a container is on it, and its
    configuration with its private directory of key copies. Every step runs; the first that failed is raised after
    the last (`down` removes what is left by its label). With
    `network_id`, the network goes by that ID and the configuration only
    if this call removed it, so a network and directory that a new start
    made under the same names stay. Ctrl-C is ignored meanwhile, by the
    engine commands too, so a second one cannot cut the removal short."""
    errors: list[TokenCrateError] = []
    # By name, the configuration goes whatever happens to the network.
    removed = not network_id
    interrupt = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        for item in containers:
            try:
                engine.remove_containers([item])
            except TokenCrateError as error:
                errors.append(error)
        try:
            if network_id:
                removed = engine.remove_network_id(network_id)
            else:
                engine.remove_network(network)
        except TokenCrateError as error:
            errors.append(error)
        if removed:
            shutil.rmtree(directory, ignore_errors=True)
            shutil.rmtree(keyfiles.private_directory(directory), ignore_errors=True)
    finally:
        signal.signal(signal.SIGINT, interrupt)
    if errors:
        raise TokenCrateError(f"{errors[0]}; bash bin/tokencrate down removes what is left")


def plan(
    settings: Settings,
    engine: Engine,
    configuration: profiles.Configuration,
    agent: str,
    profile: str,
    project: Path,
    *,
    feature_names: str | None = None,
    ui: features.Feature | None = None,
    egress: str = "",
    cloud: bool = False,
    home: Path | None = None,
    memory: str = "",
    skill_request: SkillRequest | None = None,
    checked_ui: features.Feature | None = None,
) -> Launch:
    """The one pre-flight of every agent container start. `project` is the
    resolved project directory (`resolve_project_directory`, or a scratch
    directory the wrapper made). `egress` is the value of `--egress` with
    `--cloud`'s joined to it (`allowlists.resolve`; empty: offline). With
    `cloud` the start gets a copy of the keys file's lines its allowlists
    name, which needs a route out; `egress` alone mounts no keys. A terminal start runs on a network of
    its own beside its session proxy (`Launch.session`), which relays the
    model services to it. `skill_request` holds `--skills` and
    `--skill-sets` (`SkillRequest`). `checked_ui` adds a UI to the image
    of a terminal start (the containment check of `smoke --agent --ui`).
    `feature_names` is the pi selection (`--features`, else LLM_FEATURES),
    to which the browser UI `ui` is added. The home is the per-project one unless the caller has one
    of its own (the containment check uses a scratch home). `memory` is
    the scope of `--memory` (`project` or `global`), which needs the memory
    feature. A selection that
    asks for a GPU render node gets it (`render_node`), with a warning when
    a model service runs on that GPU. With LLM_MODEL_SERVER false the
    start has no profile, so `--profile` and an
    offline terminal start, whose relay would have nothing to reach,
    are refused. The keys file is checked first, before the profile and the pre-flight, which all cost
    something, and the render node before the pre-flight."""
    if cloud and not egress:
        raise TokenCrateError(CLOUD_NEEDS_EGRESS)
    keys = cloud_keys_file(settings, project) if cloud else None
    policy = allowlists.resolve(settings.root, egress) if egress else None
    copies = session_copies(settings, project, policy, keys)
    access = policy.mode if policy else "offline"
    if access == "offline" and ui is None and not settings.model_server:
        raise TokenCrateError(OFFLINE_NEEDS_MODEL_SERVER)
    if settings.model_server:
        profile = chosen_profile(settings, profile)
    elif profile:
        raise TokenCrateError(PROFILE_NEEDS_MODEL_SERVER)
    home = home or agent_home_directory(settings, agent, project)
    selected = selected_features(settings, feature_names)
    for added in (ui, checked_ui):
        if added is not None and all(entry.name != added.name for entry in selected):
            selected.append(added)
    names = {entry.name for entry in selected}
    if memory and "memory" not in names:
        raise TokenCrateError("--memory needs the memory feature (--features, --stack, or LLM_FEATURES)")
    node = render_node(selected)
    if node and settings.uses("amd"):
        asking = ", ".join(entry.name for entry in selected if entry.render_node)
        warn(
            f"{asking} shares the AMD GPU with a model service on amd: rendering and the model slow each other, "
            "and the model's memory (GTT on an integrated GPU) leaves less for rendering."
        )
    variables = prepare(
        settings, engine, configuration, agent, profile, project, home, selected=selected, ui=ui, request=skill_request
    )
    proxied = access in FORWARDING or ui is None
    relays: list[allowlists.Relay] = []
    if ui is None:
        # A terminal session's relay sits where the services are. On the default network,
        # beside a route out, it sends to their forwarders' addresses
        # (`model_address`), since a name there could reach a resolver
        # outside; offline, on `agents`, it
        # sends to their names, which only the engine's resolver answers
        # and which follow a service `up` recreated.
        offline = access == "offline"
        network = "agents" if offline else "default"
        if settings.model_server:
            found = llama_address(engine, network)
            relays.append(allowlists.Relay("llama", RELAY_PORTS["llama"], "llama" if offline else found, 8080))
        if "judge" in names and settings.judge_server and (found := model_address(engine, "judge", network)):
            relays.append(
                allowlists.Relay("judge", RELAY_PORTS["judge"], "judge" if offline else found, runtime.JUDGE_PORT)
            )
    arguments = memory_arguments(settings, home, memory) if memory else ()
    warn_about(access, keys, memory, copies)
    peers = FILTERED_UI if ui is not None and proxied else ""
    if keys and not settings.model_server:
        print(
            f"No local model ({NO_MODEL_SERVER}): pi starts on its default model of the first provider "
            "keyed in the session's lines; /model picks another.",
            flush=True,
        )
    if node:
        print(f"GPU render node: {node}, passed to the agent container.", flush=True)
    service = "agent-ui" if ui is not None else f"agent-{agent}"
    compose_profiles = ("ui",) if ui is not None else (service,)
    return Launch(
        agent,
        service,
        compose_profiles,
        project,
        home,
        profile,
        access,
        keys,
        variables,
        arguments,
        node,
        policy,
        proxied,
        tuple(relays),
        peers,
        settings.build_dir,
        settings.agents_dir / "egress" / agent_home_name(project),
        copies,
    )
