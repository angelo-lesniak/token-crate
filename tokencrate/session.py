"""What one agent container start is made of.

`agents` opens a terminal session, `uis` starts a browser UI, and
`smoke --agent` runs the containment check; all three mount the same
project, use the same per-project home, pass the same pre-flight, and run
the image the selected features render. `plan` is the one pre-flight:
it checks the keys file, resolves the profile and the home, prepares the
mounts, renders the image, and warns once, and returns a `Launch` whose
`build` and `run` are the only way a start reaches Compose. Every `run`
names its container, stops it on any unwind, and carries the Compose profiles,
the access, the keys mount (`run_arguments`), the GPU render node a
feature asks for (`render_node`), and with a route out the addresses of
the model server (`llama_address`), the judge (`judge_url`), and the
memory server (`memory_address`) of the plan; a caller
chooses only the command, whether to detach, and the terminal. A start
with an allowlist (`--egress <lists>`, `--egress report`) or `--no-peers`
runs inside `Launch.session`: its own network, shared only with its
session proxy and port forwarder; the proxy relays the model services
and forwards to the allowed hosts (`allowlists`). The cloud keys file is
checked by `cloud_keys_file` and never read by the wrapper.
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

from . import TokenCrateError, allowlists, devices, features, profiles, runtime, skills, warn
from .agenthome import GLOBAL_MEMORY, MEMORY_DIRECTORY, agent_home_name, persistent_directories
from .devices import DRI_DIRECTORY, DRM_CLASS
from .engine import Engine
from .env import CLOUD_ONLY_HINT, Settings, require_private

# Refused by the `agent` and `smoke --agent` handlers before the pre-flight.
FEATURES_ARE_PI_ONLY = "--features applies to pi only; oh-my-pi has no features"
UI_IS_PI_ONLY = "--ui applies to pi only; a browser UI is built into the pi image"
STACK_IS_PI_ONLY = "--stack applies to pi only; a stack names features, and oh-my-pi has no features"
# oh-my-pi fills unset variables from the project's `.env` files, base URLs
# included, so a project could send a key elsewhere; pi reads no such file.
CLOUD_IS_PI_ONLY = (
    "--cloud applies to pi only; oh-my-pi reads provider settings from the project's .env files, "
    "which could redirect a key"
)
MEMORY_IS_PI_ONLY = "--memory applies to pi only; the memory features are pi features"
# The keys need a route out; which one is the user's to name. One constant,
# so the answer to whether --cloud alone should mean an allowlist changes
# one place.
CLOUD_NEEDS_EGRESS = (
    "--cloud needs a route out: name the provider's allowlist (--cloud anthropic), every host (--cloud all), "
    "or the hosts with --egress (--cloud --egress anthropic,pypi)"
)
# LLM_MODEL_SERVER=false: no profile is served, so a session's model is a
# cloud model of the keys file.
NO_MODEL_SERVER = "LLM_MODEL_SERVER is false"
PROFILE_NEEDS_MODEL_SERVER = f"--profile names a local profile, and {NO_MODEL_SERVER}; omit it"
HINDSIGHT_NEEDS_MODEL_SERVER = (
    f"the hindsight feature needs the memory server, which extracts with the local model, and {NO_MODEL_SERVER}; "
    "keep --memory with the memory feature instead"
)
# The features whose store `--memory` retains; the memory server is the
# hindsight feature's.
MEMORY_FEATURES = ("memory", "hindsight")
NO_MEMORY_SERVER = "no memory server is on the memory network (run: bash bin/tokencrate up)"
UNSAFE_PATH_CHARACTERS = set(" \t\n,:$\"'")
# Where `--cloud` mounts the keys file, read-only; the entrypoint exports
# its lines and refuses to start without it when the start asked for it
# (TOKENCRATE_CLOUD).
KEYS_MOUNT_TARGET = "/etc/tokencrate/cloud-keys"
MEMORY_MOUNT_TARGET = f"/home/agent/{MEMORY_DIRECTORY}"
HINDSIGHT_PORT = 8888
# The ports the session proxy relays the model services on, each to one
# service (`allowlists.Relay`); the agent reaches them at the proxy's
# address, so llama and the memory server keep their usual port.
RELAY_PORTS = {"llama": 8080, "judge": 8081, "hindsight": HINDSIGHT_PORT}
# The accesses whose session proxy is the session's forward proxy.
FORWARDING = ("filtered", "report")
# How long a start waits for the session proxy to listen.
PROXY_START_TIMEOUT = 20
# Squid's line for each listener it opened (cache_log on stderr).
ACCEPTING_RE = re.compile(r"Accepting (?:reverse-proxy )?HTTP Socket connections at \S+ local=\S*:(\d+)")
# Who else a filtered or report start shares a network with, a line of
# its allowlist block (`allowlists.start_lines`).
FILTERED_UI = (
    "the other browser UIs share the ui network, and a process in this UI can reach their daemons: it is only "
    "as filtered as the least filtered UI beside it"
)
# {memory}: empty, or MEMORY_PEERS when the session joins the memory network.
FILTERED_PEERS = (
    "other filtered and report sessions share the filtered network (--no-peers leaves it){memory}, and a process "
    "in this session can reach theirs: it is only as filtered as the least filtered session beside it"
)
MEMORY_PEERS = ", and the memory network, where sessions started with --egress all sit too"
# The memory network is every project's: a session with a route out
# reaches the memory server there, beside the other sessions.
NO_PEERS_MEMORY = (
    "--no-peers with the hindsight feature's memory server needs an offline session: with a route out the "
    "session reaches the memory server on the memory network, which other sessions share (drop --egress or "
    "--cloud, --no-peers, or the hindsight feature)"
)
# An offline --no-peers session reaches only its relay; with nothing to
# relay it would reach nothing.
NO_PEERS_NEEDS_MODEL_SERVER = (
    f"--no-peers without a route out reaches the local model through its relay, and {NO_MODEL_SERVER}: name the "
    "provider's allowlist (--cloud <allowlist> --no-peers; smoke --agent: --egress <allowlist> --no-peers)"
)
# A network with a route out cannot be kept apart from the internal ones
# on rootless Podman: netavark lets UDP from it into every internal bridge.
NO_PEERS_ALL = (
    "--no-peers needs a session without a route out of its own: --egress all and --cloud all put the session "
    "on a network that rootless Podman cannot keep apart from the internal networks. For an isolated session "
    "name its hosts (--egress <allowlists> --no-peers) or start it offline (--no-peers)"
)


def cloud_keys_file(settings: Settings, project: Path) -> Path:
    """The file `--cloud` mounts: a regular file of the calling user,
    readable by that user alone, whose path a `-v` argument can carry,
    outside every directory an agent container or an image build reads,
    since those would carry it into every session. The wrapper never
    opens it; the entrypoint reads it."""
    path = settings.cloud_keys_file
    try:
        info = os.stat(path)
    except FileNotFoundError:
        raise TokenCrateError(
            f"no cloud keys file at {path}; write one NAME=value line per provider key there "
            "(.env.example describes it), or set LLM_CLOUD_KEYS_FILE"
        ) from None
    if not stat.S_ISREG(info.st_mode):
        raise TokenCrateError(f"the cloud keys file is not a regular file: {path}")
    require_private(path, info)
    if ":" in str(path) or "," in str(path):
        raise TokenCrateError(f"the cloud keys file path contains ':' or ',', which a mount cannot carry: {path}")
    places = [("the project", project)] + [(p.label, p.path) for p in settings.storage if p.refuses_keys]
    for label, directory in places:
        if path.is_relative_to(directory):
            raise TokenCrateError(
                f"the cloud keys file lies inside {label} ({directory}), which agent containers read; move it"
            )
    return path


def run_arguments(keys: Path | None) -> tuple[str, ...]:
    """The arguments of the Compose `run` that mount the keys file: no
    Compose file and no variable carries it."""
    return ("-v", f"{keys}:{KEYS_MOUNT_TARGET}:ro", "-e", "TOKENCRATE_CLOUD=1") if keys else ()


def warn_about(access: str, keys: Path | None, memory: str = "", address: str = "") -> None:
    """What a start with a route out, or with the keys file, gives away.
    The allowlist of a filtered start is printed when its proxy starts
    (`allowlists.start_lines`)."""
    egress = access != "offline"
    if access == "all":
        warn("this agent session has internet access (--egress all).")
    if keys:
        # An allowlist limits where the session connects, not what it reads.
        whole = " (all of them: the allowlist does not narrow the mounted file)" if access == "filtered" else ""
        warn(
            f"this session offers the cloud providers keyed in {keys}: prompts, file contents, and the "
            f"conversation so far go to a cloud model you pick, and every process in the session can read the "
            f"keys{whole}."
        )
    if keys and memory:
        warn(
            f"what the {memory} memory puts in a prompt, notes and recalled memories, go to the cloud model "
            "with each request, and what this session writes there reaches later sessions."
        )
    if egress and memory == "global":
        warn(
            "the global memory store holds every project's notes, and this session has a route out: "
            "a process in it can send them off this machine."
        )
    if address:
        warn(
            "this session reaches every project's Hindsight bank and has a route out: a process in it can send "
            "them off this machine, and what web content makes it store reaches later sessions, offline ones included."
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


def llama_address(engine: Engine, network: str = "default") -> str:
    """The model server's address for a session with a route out:
    compose/agent-llama.yaml makes it the hosts entry of the server's
    name, so no resolver sees the name. A session proxy relays to its
    address on the network the proxy shares with it (`model_address`)."""
    engine.running_llama_id()
    address = model_address(engine, "llama", network)
    if not address:
        raise TokenCrateError(
            f"the llama service has no IPv4 address on the {network} network (run: bash bin/tokencrate up)"
        )
    return address


def memory_address(engine: Engine) -> str:
    """The memory server's address on the memory network, for a session
    with a route out: compose/agent-memory.yaml makes it the hosts entry
    of the server's name, so no resolver sees the name."""
    return service_address(engine, "hindsight", "memory")


def judge_url(settings: Settings, engine: Engine) -> str:
    """TOKENCRATE_JUDGE_URL for a start with a route out: the judge's
    IPv4 address on the default network (`model_address`), never its
    name, which that container's resolver could send off the machine;
    empty when LLM_JUDGE_SERVER is off or the judge is not running, and
    the judge feature then stays silent."""
    if not settings.judge_server:
        return ""
    address = model_address(engine, "judge", "default")
    return f"http://{address}:{runtime.JUDGE_PORT}" if address else ""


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
    mounted or touched. The home is readable by the calling user only:
    transcripts carry what the session saw, keys an `agent --cloud`
    session printed included."""
    for relative in persistent_directories(agent, state):
        make_bind_source(home / relative)
    home.chmod(0o700)


def memory_arguments(settings: Settings, home: Path, project: Path, scope: str, server: bool) -> tuple[str, ...]:
    """The `run` arguments of `agent pi --memory <scope>`: the pi-memory
    store bound from the project's home, or for `global` the one store of
    every project, readable by the calling user only. With `server` the
    hindsight feature gets its bank (one per project home, or one for all) and
    the project's approval, without which it stays inert."""
    if scope == "project":
        store, bank = home / MEMORY_DIRECTORY, home.name
    else:
        store, bank = settings.agents_dir / "pi" / GLOBAL_MEMORY, "global"
    make_bind_source(store)
    store.chmod(0o700)
    arguments = ("-v", f"{store}:{MEMORY_MOUNT_TARGET}")
    if server:
        arguments += ("-e", f"HINDSIGHT_BANK_ID=tokencrate::{bank}", "-e", f"HINDSIGHT_OPT_IN_PATHS={project}")
    return arguments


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
    render, and the variables those add up to. `selected` is the pi selection (oh-my-pi has none); with `ui`, the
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
    if agent == "pi":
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
    """The proxy's log file, readable by the calling user only, in
    directories only that user can enter; a later session appends."""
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
    mounted project and home, the access and the keys file it was granted,
    and the variables every Compose call of the start carries."""

    agent: str
    service: str
    compose_profiles: tuple[str, ...]
    project: Path
    home: Path
    profile: str
    # offline, all, filtered, or report (`allowlists.Policy.mode`).
    access: str
    keys: Path | None
    variables: dict[str, str]
    # The `run` arguments of `--memory` (`memory_arguments`).
    memory: tuple[str, ...] = ()
    # With a route out of its own and the model server, its address
    # (`llama_address`); it adds the llama overlay.
    llama: str = ""
    # With a route out of its own, the judge's address (`judge_url`); the
    # egress overlay leaves the variable empty otherwise.
    judge: str = ""
    # With a route out and --memory, the memory server's address
    # (`memory_address`); it adds a memory overlay.
    memory_server: str = ""
    # The GPU render node the selection asks for (`render_node`); it adds
    # the render-node overlay, and the render-group one for a node not
    # everyone may open.
    render_node: str = ""
    # A filtered or report start's hosts.
    policy: allowlists.Policy | None = None
    no_peers: bool = False
    # Whether the start runs on a session network of its own
    # (`Launch.session`): filtered, report, or --no-peers.
    proxied: bool = False
    # What the session proxy relays to a terminal session.
    relays: tuple[allowlists.Relay, ...] = ()
    # Who else a filtered or report start shares a network with
    # (FILTERED_UI, FILTERED_PEERS), printed with its allowlist.
    peers: str = ""
    # The build directory (`session_names`) and the start's directory of
    # proxy logs.
    build_dir: Path = Path()
    logs: Path = Path()

    @property
    def forwarding(self) -> bool:
        """Whether the session proxy is the session's forward proxy."""
        return self.access in FORWARDING

    @property
    def proxy_ports(self) -> set[int]:
        """The ports the session proxy listens on."""
        return {relay.port for relay in self.relays} | ({allowlists.FORWARD_PORT} if self.forwarding else set())

    def network(self, name: str) -> str:
        """The network a port forwarder joins to reach the container `name`
        of this start (`publish.start`): its session network when it has
        one, otherwise `ui` for a browser UI, the default network with a
        route out of its own, and `agents` offline. The forwarder has a
        route out, so it joins no other: never `filtered` or `memory`."""
        if self.proxied:
            return session_names(self.build_dir, name).network
        if self.service == "agent-ui":
            return "ui"
        return "default" if self.access == "all" else "agents"

    def build(self, engine: Engine) -> None:
        """The image, from the rendered Dockerfile, and the session proxy's
        when the start runs one. The egress overlay only changes networks,
        so a build never needs it."""
        engine.compose("build", self.service, compose_profiles=self.compose_profiles, **self.variables)
        if self.proxied:
            engine.compose("build", "session-proxy", compose_profiles=("session-proxy",), **self.variables)

    @contextlib.contextmanager
    def session(self, engine: Engine, name: str, *, keep: bool = False):
        """The session network and proxy of the start named `name`, or None
        for a start without them. The network is internal. The proxy
        forwards (filtered, report), relays (`relays`), or both; it is
        refused unless it listens on every port and its bridge passes
        `runtime.require_isolated_bridge`. When the start ends, the
        container `name`, the proxy, the network, and the configuration
        go (`end_session`); after the yield, `keep` leaves them for a
        detached UI, whose `ui stop` and replacement remove them. A
        failure before the yield always removes them."""
        if not self.proxied:
            yield None
            return
        names = session_names(self.build_dir, name)
        log = self.logs / f"{names.rest}.jsonl" if self.forwarding else None
        containers = [{"Id": name}, {"Id": names.container}]
        reached = False
        try:
            shutil.rmtree(names.directory, ignore_errors=True)
            names.directory.mkdir(parents=True)
            engine.create_network(names.network)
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
        # stale (`runtime.warn_about_stale_llama_entries`).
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
        arguments of the start's networks: the route out of its own
        (agent-egress), the session network (agent-session) with the
        proxy variables (agent-filtered) and the peers' network
        (agent-peers), and the model services by address, on the relay
        when there is one."""
        if self.proxied and proxy is None:
            raise TokenCrateError("a start with a session proxy runs inside Launch.session")
        overlays = ["agent-egress"] if self.access == "all" else []
        variables = dict(self.variables)
        arguments: tuple[str, ...] = ()
        llama, judge, hindsight = self.llama, self.judge, self.memory_server
        memory_overlay = "agent-memory"
        if proxy is not None:
            overlays.append("agent-session")
            variables["TOKENCRATE_SESSION_NETWORK"] = proxy.network_name
            if self.forwarding:
                overlays.append("agent-filtered")
                variables["TOKENCRATE_EGRESS_PROXY"] = f"http://{proxy.container}:{allowlists.FORWARD_PORT}"
                variables["TOKENCRATE_PROXY_ADDRESS"] = proxy.address
                if not self.no_peers and self.service != "agent-ui":
                    overlays.append("agent-peers")
            if self.access == "report":
                arguments += ("-e", "TOKENCRATE_EGRESS_REPORT=1")
            relayed = {relay.name for relay in self.relays}
            llama = proxy.address if "llama" in relayed else ""
            judge = f"http://{proxy.address}:{RELAY_PORTS['judge']}" if "judge" in relayed else ""
            if "hindsight" in relayed:
                hindsight, memory_overlay = proxy.address, "agent-relay-memory"
        if llama:
            overlays.append("agent-llama")
            variables["TOKENCRATE_LLAMA_ADDRESS"] = llama
        if hindsight:
            overlays.append(memory_overlay)
            variables["TOKENCRATE_MEMORY_ADDRESS"] = hindsight
        if judge:
            arguments += ("-e", f"TOKENCRATE_JUDGE_URL={judge}")
        return tuple(overlays), variables, arguments


def end_session(engine: Engine, network: str, containers: list[dict], directory: Path, *, network_id: str = "") -> None:
    """Remove a session's containers (`Engine.remove_containers`), then its
    network, which the engine refuses while a container is on it, and its
    configuration. Every step runs; the first that failed is raised after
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
    no_peers: bool = False,
    home: Path | None = None,
    memory: str = "",
    skill_request: SkillRequest | None = None,
    checked_ui: features.Feature | None = None,
) -> Launch:
    """The one pre-flight of every agent container start. `project` is the
    resolved project directory (`resolve_project_directory`, or a scratch
    directory the wrapper made). `egress` is the value of `--egress` with
    `--cloud`'s joined to it (`allowlists.resolve`; empty: offline). With
    `cloud` the start gets the keys file, which needs a route out;
    `egress` alone mounts no keys. `no_peers` puts a terminal start on a
    network of its own beside a relay (`Launch.session`). `skill_request` holds `--skills` and
    `--skill-sets` (`SkillRequest`). `checked_ui` adds a UI to the image
    of a terminal start (the containment check of `smoke --agent --ui`).
    `feature_names` is the pi selection (`--features`, else LLM_FEATURES;
    oh-my-pi has none), to which the browser UI `ui` is added. The home is the per-project one unless the caller has one
    of its own (the containment check uses a scratch home). `memory` is
    the scope of `--memory` (`project` or `global`), which needs a memory
    feature; the memory server serves a session on the default profile alone,
    the model it extracts with. An offline session reaches it on the
    agents network, or with `no_peers` through the relay; one with a route
    out gets its address on the memory network (`memory_address`), which
    `no_peers` refuses, since that network is shared. With
    a route out of its own (`--egress all`), a start gets the model
    server's address (`llama_address`) and a pi start with the judge
    feature the judge's (`judge_url`); a terminal start with a session
    proxy gets them through the relay. A selection that
    asks for a GPU render node gets it (`render_node`), with a warning when
    a model service runs on that GPU. With LLM_MODEL_SERVER false the
    start has no profile, so `--profile`, the memory server, and an
    offline `no_peers` start, whose relay would have nothing to reach,
    are refused. The keys file is checked first, before the profile and the pre-flight, which all cost
    something, and the render node before the pre-flight."""
    if cloud and not egress:
        raise TokenCrateError(CLOUD_NEEDS_EGRESS)
    keys = cloud_keys_file(settings, project) if cloud else None
    policy = allowlists.resolve(settings.root, egress) if egress else None
    access = policy.mode if policy else "offline"
    if no_peers and access == "all":
        raise TokenCrateError(NO_PEERS_ALL)
    if no_peers and access == "offline" and not settings.model_server:
        raise TokenCrateError(NO_PEERS_NEEDS_MODEL_SERVER)
    if settings.model_server:
        profile = chosen_profile(settings, profile)
    elif profile:
        raise TokenCrateError(PROFILE_NEEDS_MODEL_SERVER)
    home = home or agent_home_directory(settings, agent, project)
    selected = selected_features(settings, feature_names) if agent == "pi" else None
    for added in (ui, checked_ui):
        if added is not None and all(entry.name != added.name for entry in selected):
            selected.append(added)
    names = {entry.name for entry in selected or []}
    if memory and not names & set(MEMORY_FEATURES):
        raise TokenCrateError("--memory needs the memory or hindsight feature (--features, --stack, or LLM_FEATURES)")
    node = render_node(selected or [])
    if node and settings.uses("amd"):
        asking = ", ".join(entry.name for entry in selected if entry.render_node)
        warn(
            f"{asking} shares the AMD GPU with a model service on amd: rendering and the model slow each other, "
            "and the model's memory (GTT on an integrated GPU) leaves less for rendering."
        )
    hindsight = bool(memory) and "hindsight" in names
    if hindsight and not settings.model_server:
        raise TokenCrateError(HINDSIGHT_NEEDS_MODEL_SERVER)
    server = hindsight and settings.memory_server
    if server and no_peers and access != "offline":
        raise TokenCrateError(NO_PEERS_MEMORY)
    if hindsight and not server:
        warn("the hindsight feature stays inert in this session: LLM_MEMORY_SERVER is false.")
    if server and profile != settings.default_profile:
        raise TokenCrateError(
            f"the memory server extracts memories with LLM_DEFAULT_PROFILE ({settings.default_profile or 'unset'}); "
            f"a --memory session with the hindsight feature on {profile} would swap the model at every extraction "
            "(start it without --profile, or without the hindsight feature)"
        )
    variables = prepare(
        settings, engine, configuration, agent, profile, project, home, selected=selected, ui=ui, request=skill_request
    )
    proxied = access in FORWARDING or no_peers
    direct = access == "all"
    llama = llama_address(engine) if direct and settings.model_server else ""
    relays: list[allowlists.Relay] = []
    if proxied and ui is None:
        # The relay sits where the services are. On the default network,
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
        if server and offline and service_address(engine, "hindsight", "agents"):
            relays.append(allowlists.Relay("hindsight", RELAY_PORTS["hindsight"], "hindsight", HINDSIGHT_PORT))
    address = memory_address(engine) if server and access != "offline" else ""
    relayed = any(relay.name == "hindsight" for relay in relays)
    if server and (access != "offline" or no_peers) and not (address or relayed):
        server = False
        warn(f"the hindsight feature stays inert in this session: {NO_MEMORY_SERVER}.")
    arguments = memory_arguments(settings, home, project, memory, server) if memory else ()
    judge = judge_url(settings, engine) if direct and "judge" in names else ""
    warn_about(access, keys, memory, address)
    peers = ""
    if ui is not None and proxied:
        peers = FILTERED_UI
    elif access in FORWARDING and not no_peers:
        peers = FILTERED_PEERS.format(memory=MEMORY_PEERS if address else "")
    if keys and not settings.model_server:
        print(
            f"No local model ({NO_MODEL_SERVER}): pi starts on its default model of the first provider "
            "keyed in the file; /model picks another.",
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
        llama,
        judge,
        address,
        node,
        policy,
        no_peers,
        proxied,
        tuple(relays),
        peers,
        settings.build_dir,
        settings.agents_dir / "egress" / agent_home_name(project),
    )
