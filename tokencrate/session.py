"""One session: a terminal agent or a browser UI, from its options to its end.

`agents` opens a terminal session, `uis` starts a browser UI, and
`smoke --agent` runs the containment check. `plan` is the one pre-flight of
all three: it checks the key files, resolves the profile, the skills, and
the home, prepares the mounts, renders the image's Dockerfile, and warns
once. It returns a `Launch`: the `services.Session` its containers are
described from, and what starts and ends them. `end_session` removes
everything a session owns, by its label.

The cloud keys file is read only for a `--cloud` start, which gets a copy of
the lines its allowlists name (`keyfiles.session_cloud_keys`); the Git
tokens file only for a start whose allowlists admit a host with a token
line, which gets a copy of those lines alone. Each copy is written into the
session's private directory and mounted into its agent container alone.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from . import (
    TokenCrateError,
    allowlists,
    devices,
    features,
    images,
    keyfiles,
    profiles,
    runtime,
    services,
    skills,
    warn,
)
from .agenthome import GLOBAL_MEMORY, MEMORY_DIRECTORY, agent_home_name, persistent_directories
from .containers import CONFIG_LABEL, ROLE_LABEL, SESSION_LABEL
from .devices import DRI_DIRECTORY, DRM_CLASS
from .engine import Engine, label, name_of, state_of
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
# How long a start waits for the session's proxy and publisher to listen.
HELPER_START_TIMEOUT = 20
# An offline terminal session reaches the model server and nothing else.
OFFLINE_NEEDS_MODEL_SERVER = (
    f"an offline session reaches only the local model, and {NO_MODEL_SERVER}: name the "
    "provider's allowlist (agent: --cloud <allowlist>; smoke --agent: --egress <allowlist>)"
)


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
    """A key file as a start may use it: a regular file outside the project
    and every directory an agent container or an image build reads, since
    those would carry it into every session. That only its owner may open it
    is checked on the file `keyfiles.read_lines` opens, when the start reads
    its lines."""
    try:
        info = os.stat(path)
    except OSError as error:
        raise TokenCrateError(f"{label} could not be read: {path} ({error.strerror})") from None
    if not stat.S_ISREG(info.st_mode):
        raise TokenCrateError(f"{label} is not a regular file: {path}")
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
        names = [name for copy in copies if copy.target == keyfiles.CLOUD_KEYS_MOUNT_TARGET for name in copy.names]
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
    if not str(resolved).isprintable():
        # A control character, or a byte that is not UTF-8.
        shown = str(resolved).encode("unicode_escape", "backslashreplace").decode()
        raise TokenCrateError(f"project path contains characters that cannot be printed: {shown}")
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
    skills of the `selected` features), and the llama service itself. With
    LLM_MODEL_SERVER false there is no profile and no llama service to
    check."""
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
        llama = engine.running("llama")
        if llama is None:
            raise TokenCrateError(f"{runtime.LLAMA_NOT_RUNNING}; or, {CLOUD_ONLY_HINT}")
        if label(llama, CONFIG_LABEL) != runtime.config_digest(settings):
            raise TokenCrateError(
                "the running llama configuration differs from the rendered files; run: bash bin/tokencrate up"
            )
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


def memory_store(settings: Settings, home: Path, scope: str) -> Path:
    """The pi-memory store of `agent pi --memory <scope>`: the project's, or
    for `global` the one of every project (mode 0700, hygiene)."""
    store = home / MEMORY_DIRECTORY if scope == "project" else settings.agents_dir / "pi" / GLOBAL_MEMORY
    make_bind_source(store)
    store.chmod(0o700)
    return store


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


def render_image(settings: Settings, selected: list[features.Feature]) -> str:
    """Render the Dockerfile of the selected features; the tag it returns
    names the selection and is part of the image's name."""
    tag = features.render(settings.root, settings.build_dir, selected)
    names = ", ".join(entry.name for entry in selected if entry.kind == "feature") or "none"
    shown = "".join(f"; UI: {entry.name}" for entry in selected if entry.kind == "ui")
    print(f"Features: {names}{shown} (image tag suffix {tag}).", flush=True)
    return tag


def create_log(path: Path) -> None:
    """The proxy's log file (mode 0600 in directories of mode 0700, as
    hygiene); a later session appends."""
    for directory in (path.parent.parent, path.parent):
        make_bind_source(directory)
        directory.chmod(0o700)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600))


def last_lines(engine: Engine, container: str) -> str:
    result = engine.command("logs", "--tail", "5", container, capture=True, check=False)
    return ((result.stdout or "") + (result.stderr or "")).strip()


def wait_for_lines(engine: Engine, container: str, lines: Iterable[str]) -> None:
    """Return once the container has printed every line; refuse with its
    last ones when it stops or the wait ends first."""
    wanted = set(lines)
    try:
        for _ in runtime.poll(engine, (container,), HELPER_START_TIMEOUT, hint="Its last log lines:", interval=0.1):
            if wanted <= set(engine.command("logs", container, capture=True, check=False).stdout.splitlines()):
                return
    except TokenCrateError as error:
        raise TokenCrateError(f"{error}\n{last_lines(engine, container)}") from None


@dataclass(frozen=True)
class Launch:
    """One planned start: the session as `services` describes it, and for a
    session with a route out the hosts it may reach."""

    settings: Settings
    session: services.Session
    policy: allowlists.Policy | None = None

    def build(self, engine: Engine) -> None:
        """The images of the start, unless the engine has them from the
        same inputs (`images.build`)."""
        images.build(engine, images.agent(self.settings, self.session.features_tag))
        if self.session.proxied:
            images.build(engine, images.session_proxy(self.settings))
        if self.session.ports or self.session.ui:
            engine.pull(images.node(self.settings))

    def start_helpers(self, engine: Engine) -> None:
        """The session's volumes, its key copies, and its proxy and
        publisher, which listen when this returns. The caller holds the
        stack lock and ends the session if this fails."""
        settings, session = self.settings, self.session
        for volume in services.session_volumes(engine.host, session).values():
            engine.ensure_volume(volume)
        # After the volumes: `stale.sweep` finds a killed start by them, and
        # then removes the copies too.
        directory = services.session_directory(settings, session.id)
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)
        keyfiles.write_copies(keyfiles.private_directory(directory), session.copies)
        ready: dict[str, list[str]] = {}
        if self.policy and session.log:
            (directory / "session.conf").write_text(allowlists.session_conf(self.policy), encoding="utf-8")
            create_log(session.log)
            lines, warnings = allowlists.start_lines(self.policy, session.log)
            for line in lines:
                print(line, flush=True)
            for message in warnings:
                warn(message)
            proxy = services.proxy(engine.host, settings, session)
            engine.start(proxy)
            ready[proxy.name] = ["TokenCrate proxy: ready"]
        if session.ports:
            publisher = services.publisher(engine.host, settings, session)
            engine.start(publisher)
            specs = [argument for argument in publisher.command if argument.startswith("pub:")]
            ready[publisher.name] = [f"TokenCrate shim: {spec}" for spec in specs]
        for name, lines in ready.items():
            wait_for_lines(engine, name, lines)

    @contextlib.contextmanager
    def helpers(self, engine: Engine) -> Iterator[None]:
        """The helpers of a session that the block runs in the foreground.
        When the block ends, however it ends, everything of the session
        goes. A helper that ended before it is reported: the session had
        lost its route out or its ports."""
        needed = bool(services.session_volumes(engine.host, self.session))
        try:
            if needed:
                with engine.lock("agent"):
                    self.start_helpers(engine)
            yield
            for item in engine.containers(only=f"{SESSION_LABEL}={self.session.id}") if needed else ():
                if state_of(item) == "exited":
                    warn(f"{name_of(item)} ended while the session ran: {last_lines(engine, item['Id'])}")
        except BaseException:
            abandon(engine, self.session.id)
            raise
        end_session(engine, self.session.id)

    def run(
        self,
        engine: Engine,
        command: tuple[str, ...],
        environment: tuple[tuple[str, str], ...] = (),
        *,
        tty: bool = False,
    ) -> int:
        """The terminal session in the foreground, with its status."""
        container = services.agent(engine.host, self.settings, self.session, command)
        return engine.attach(replace(container, environment=(*container.environment, *environment)), tty=tty)


def abandon(engine: Engine, session_id: str) -> None:
    """End a session that failed or was interrupted. That failure is what the
    user needs; what the end could not remove is a line before it."""
    try:
        end_session(engine, session_id)
    except TokenCrateError as error:
        warn(str(error))


def end_session(engine: Engine, session_id: str) -> None:
    """Remove what a session owns: its agent or UI container before the
    others, so that the proxy logs what the session still had open; its
    volumes, which an engine keeps while a container uses them; and its
    proxy configuration and key copies. Every step runs; the first that
    failed is raised after the last."""
    mine = f"{SESSION_LABEL}={session_id}"
    directory = services.session_directory(engine.settings, session_id)
    errors: list[TokenCrateError] = []
    with engine.uninterrupted():
        try:
            owned = sorted(
                engine.containers(only=mine), key=lambda item: label(item, ROLE_LABEL) not in services.SESSION_ROLES
            )
            steps = [partial(engine.remove_containers, [item["Id"]]) for item in owned]
            for step in (*steps, partial(engine.remove_all, "volume", only=mine)):
                try:
                    step()
                except TokenCrateError as error:
                    errors.append(error)
        except TokenCrateError as error:
            errors.append(error)
        finally:
            shutil.rmtree(directory, ignore_errors=True)
            shutil.rmtree(keyfiles.private_directory(directory), ignore_errors=True)
    if errors:
        # A UI is nobody's leftover until `ui stop` (`stale.orphans`).
        stop = f"bash bin/tokencrate ui stop {session_id.removeprefix('ui-')}"
        remover = stop if session_id.startswith("ui-") else "the next agent, ui, or up"
        raise TokenCrateError(f"{errors[0]}; {remover} removes what is left")


def plan(
    settings: Settings,
    engine: Engine,
    configuration: profiles.Configuration,
    name: str,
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
    ports: tuple[tuple[int, int], ...] = (),
) -> Launch:
    """The one pre-flight of every session. `name` is its container's,
    `project` the resolved project directory (`resolve_project_directory`,
    or a scratch directory the wrapper made). `egress` is the value of
    `--egress` with `--cloud`'s joined to it (`allowlists.resolve`; empty:
    offline). With `cloud` the start gets a copy of the keys file's lines
    its allowlists name, which needs a route out; `egress` alone mounts no
    keys. `feature_names` is the pi selection (`--features`, else
    LLM_FEATURES), to which the browser UI `ui` is added; `checked_ui` adds
    a UI to the image of a terminal start (the containment check of
    `smoke --agent --ui`). The home is the per-project one unless the
    caller has one of its own (the containment check uses a scratch home).
    `memory` is the scope of `--memory` (`project` or `global`), which
    needs the memory feature. A selection that asks for a GPU render node
    gets it (`render_node`), with a warning when a model service runs on
    that GPU. With LLM_MODEL_SERVER false the start has no profile, so
    `--profile` and an offline terminal start, which would reach nothing,
    are refused. The keys file is checked first, before the pre-flight,
    which costs something."""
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
    home = home or agent_home_directory(settings, "pi", project)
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
    selection = require_session_ready(settings, engine, configuration, profile, skill_request, selected)
    if not settings.model_server:
        profiles.render_without_models(settings.build_dir)
    skills.ensure(skills.catalog(settings.config_dir), selection, settings.skills_dir)
    prepare_mountpoints(home, "pi", ui.ui.state if ui else None)
    settings.local_skills_dir.mkdir(parents=True, exist_ok=True)
    tag = render_image(settings, selected)
    # The judge a session asks for and `up` has started; its entrypoint then
    # refuses to start without the judge's socket.
    judge = "judge" in names and settings.judge_server and engine.running("judge") is not None
    session = services.Session(
        name=name,
        project=project,
        home=home,
        features_tag=tag,
        pids_limit=features.pids_limit(selected),
        wrapper=process_mark(os.getpid()),
        profile=profile,
        skills=selection.value,
        access=access,
        judge=judge,
        memory=memory_store(settings, home, memory) if memory else None,
        copies=copies,
        render_node=node,
        ports=ports,
        ui=ui,
    )
    if policy:
        log = settings.agents_dir / "egress" / agent_home_name(project) / f"{session.id}.jsonl"
        session = replace(session, log=log)
    warn_about(access, keys, memory, copies)
    if keys and not settings.model_server:
        print(
            f"No local model ({NO_MODEL_SERVER}): pi starts on its default model of the first provider "
            "keyed in the session's lines; /model picks another.",
            flush=True,
        )
    if node:
        print(f"GPU render node: {node}, passed to the agent container.", flush=True)
    return Launch(settings, session, policy)
