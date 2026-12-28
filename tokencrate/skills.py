"""Agent Skills: commit-pinned sources, skill sets, and the selection a
start links into the agent container.

A *source* (config/skill-sources/<source>.toml) pins skills of one public
repository at one commit, each with its tree digest, and names the skills
each one calls (`requires`). A *skill set* (config/skill-sets/<set>.toml,
local/skill-sets/<set>.toml) names skills that belong together for one
use case, as `<source>/<skill>`. Private skills below LLM_LOCAL_SKILLS_DIR
form the source `local`, which is never fetched.

The CLI runs this module in-process on the host: `skills fetch` and
`skills status` act on whole sources, and every agent start resolves its
selection with the skills its features name (`resolve`), fetches the
skills it lacks (`ensure`), and hands the container the resolved
`<source>/<skill>` list.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from . import TokenCrateError, warn
from .names import NAME_RE, SHA1_RE, SHA256_RE, load_catalog, names_list, parse_list, read_toml, relative_path
from .names import description as read_description

SKILL_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$")
# A selection entry: a skill name, or `<source>/<skill>`.
REFERENCE_RE = re.compile(r"^(?:[A-Za-z0-9][A-Za-z0-9._-]*/)?[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$")
# `<source>/<skill>`, as a manifest names a skill, so a skill of the same
# name in another source cannot make the selection ambiguous.
QUALIFIED_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$")
QUALIFIED = "<source>/<skill> name"
HOST_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)
REPOSITORY_PATH_RE = re.compile(r"^/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+(?:\.git)?$")
LICENSE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]{0,63}$")
# The source of the private skills; no manifest may take its name.
LOCAL = "local"
RESERVED = (LOCAL, "all")
SOURCES_DIR = "skill-sources"
SETS_DIR = "skill-sets"
LOCK_NAME = ".tokencrate-skills.lock"


@dataclass(frozen=True)
class Skill:
    name: str
    source: str
    path: str
    sha256: str
    # Skills of the same source this one calls by name.
    requires: tuple[str, ...] = ()

    @property
    def reference(self) -> str:
        return f"{self.source}/{self.name}"


@dataclass(frozen=True)
class Source:
    name: str
    description: str
    repository: str
    commit: str
    license: str
    skills: tuple[Skill, ...]

    def skill(self, name: str) -> Skill | None:
        return next((skill for skill in self.skills if skill.name == name), None)


@dataclass(frozen=True)
class SkillSet:
    name: str
    description: str
    # `<source>/<skill>` references, in order.
    skills: tuple[str, ...]
    origin: str = "config"


def load_allowed_hosts(path: Path) -> set[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise TokenCrateError(f"could not read allowed Git hosts: {error}") from error
    hosts = {line.strip().lower() for line in lines if line.strip() and not line.lstrip().startswith("#")}
    if not hosts or any(not HOST_RE.fullmatch(host) for host in hosts):
        raise TokenCrateError("allowed Git hosts must contain valid lowercase host names")
    return hosts


def normalize_public_repository(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
        or not REPOSITORY_PATH_RE.fullmatch(parsed.path)
    ):
        return None
    path = parsed.path[:-4] if parsed.path.lower().endswith(".git") else parsed.path
    return f"https://{parsed.hostname.lower()}{path}"


def validate_repository(value: object, allowed_hosts: set[str]) -> str:
    normalized = normalize_public_repository(value)
    if normalized is None or urlsplit(normalized).hostname not in allowed_hosts:
        raise TokenCrateError(
            "skill repositories must be credential-free HTTPS owner/repository URLs "
            "on a host listed in allowed-git-hosts.txt"
        )
    return normalized


def read_source(path: Path, allowed_hosts: set[str]) -> Source:
    name = path.stem
    if not NAME_RE.fullmatch(name) or name in RESERVED:
        raise TokenCrateError(f"unsafe skill source filename: {path.name}")
    context = f"skill source {name}"
    document = read_toml(path, {"schema", "description", "repository", "commit", "license", "skill"}, context)
    description = read_description(document, context)
    repository = validate_repository(document.get("repository"), allowed_hosts)
    commit = document.get("commit")
    if not isinstance(commit, str) or not SHA1_RE.fullmatch(commit):
        raise TokenCrateError(f"{context}: commit must be a full lowercase Git commit")
    license_id = document.get("license")
    if not isinstance(license_id, str) or not LICENSE_RE.fullmatch(license_id):
        raise TokenCrateError(f"{context}: license must be an SPDX identifier")
    raw_skills = document.get("skill")
    if not isinstance(raw_skills, list) or not raw_skills:
        raise TokenCrateError(f"{context}: at least one [[skill]] entry is required")
    skills: list[Skill] = []
    for index, raw in enumerate(raw_skills, start=1):
        where = f"{context} skill {index}"
        if not isinstance(raw, dict) or not {"name", "path", "sha256"} <= set(raw) <= {
            "name",
            "path",
            "sha256",
            "requires",
        }:
            raise TokenCrateError(f"{where}: must contain name, path, and sha256, and at most requires")
        skill_name = raw["name"]
        if not isinstance(skill_name, str) or not SKILL_NAME_RE.fullmatch(skill_name):
            raise TokenCrateError(f"{where}: name must be a lowercase Agent Skills name")
        if any(skill.name == skill_name for skill in skills):
            raise TokenCrateError(f"{context}: duplicate skill name: {skill_name}")
        digest = raw["sha256"]
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise TokenCrateError(f"{where}: sha256 must be a lowercase tree digest")
        requires = raw.get("requires", [])
        if not isinstance(requires, list) or not all(isinstance(item, str) for item in requires):
            raise TokenCrateError(f"{where}: requires must be a list of skill names")
        skills.append(
            Skill(skill_name, name, relative_path(raw["path"], "path", where), digest, tuple(dict.fromkeys(requires)))
        )
    names = {skill.name for skill in skills}
    for skill in skills:
        unknown = [required for required in skill.requires if required not in names or required == skill.name]
        if unknown:
            raise TokenCrateError(
                f"{context}: {skill.name} requires {', '.join(unknown)}, which the source does not pin"
            )
    return Source(name, description, repository, commit, license_id, tuple(skills))


def catalog(config_dir: Path) -> dict[str, Source]:
    """The shipped skill sources below config_dir, read against its host allowlist."""
    hosts = load_allowed_hosts(config_dir / SOURCES_DIR / "allowed-git-hosts.txt")
    return load_catalog(config_dir / SOURCES_DIR, lambda path: read_source(path, hosts), "skill source")


def read_skill_set(path: Path, origin: str) -> SkillSet:
    name = path.stem
    if not NAME_RE.fullmatch(name) or name == "all":
        raise TokenCrateError(f"unsafe skill set filename: {path.name}")
    context = f"skill set {name}"
    document = read_toml(path, {"schema", "description", "skills"}, context)
    description = read_description(document, context)
    members = names_list(document, "skills", context, QUALIFIED_RE, QUALIFIED)
    if not members:
        raise TokenCrateError(f"{context}: skills must name at least one skill")
    return SkillSet(name, description, members, origin)


def skill_sets(root: Path) -> dict[str, SkillSet]:
    """The skill sets under config/skill-sets and local/skill-sets, by name;
    a name in both is refused."""
    found: dict[str, SkillSet] = {}
    for origin in ("config", "local"):
        directory = root / origin / SETS_DIR
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.toml"), key=lambda item: item.stem):
            entry = read_skill_set(path, origin)
            if entry.name in found:
                raise TokenCrateError(f"skill set {entry.name} exists in both config/{SETS_DIR} and local/{SETS_DIR}")
            found[entry.name] = entry
    return dict(sorted(found.items()))


def local_skills(local_dir: Path) -> list[str]:
    """The private skills: the directories below LLM_LOCAL_SKILLS_DIR that
    hold a SKILL.md and carry a skill name."""
    if not local_dir.is_dir():
        return []
    return sorted(
        path.name
        for path in local_dir.iterdir()
        if path.is_dir()
        and not path.is_symlink()
        and SKILL_NAME_RE.fullmatch(path.name)
        and (path / "SKILL.md").is_file()
    )


# --- Git ---------------------------------------------------------------------


# What `git rev-parse --local-env-vars` lists: the variables that tie a call to
# a repository. Git sets GIT_DIR for aliases and hooks, and some shells export
# it; with it, the calls below would act on the user's own repository.
GIT_LOCAL_VARIABLES = frozenset(
    (
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_INTERNAL_SUPER_PREFIX",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    )
)


def git_environment() -> dict[str, str]:
    environment = {name: value for name, value in os.environ.items() if name not in GIT_LOCAL_VARIABLES}
    environment.update(
        {
            "GIT_ASKPASS": "/bin/false",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_COUNT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "HOME": tempfile.gettempdir(),
        }
    )
    return environment


def git(path: Path, *arguments: str) -> str:
    command = [
        "git",
        "-c",
        "credential.helper=",
        "-c",
        "core.askPass=/bin/false",
        "-c",
        "http.followRedirects=false",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.untrackedCache=false",
        "-C",
        str(path),
        *arguments,
    ]
    result = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=git_environment(),
    )
    if result.returncode != 0:
        raise TokenCrateError(f"git {' '.join(arguments[:2])} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def checkout_subtree(repository: str, commit: str, subpath: str, workdir: Path) -> Path:
    """Fetch exactly one commit and return the requested subtree inside workdir."""
    clone = workdir / "repository"
    clone.mkdir()
    git(clone, "init", "-q")
    git(clone, "remote", "add", "origin", repository)
    git(clone, "fetch", "-q", "--depth=1", "origin", commit)
    git(clone, "checkout", "-q", "--detach", "FETCH_HEAD")
    head = git(clone, "rev-parse", "HEAD").lower()
    if head != commit:
        raise TokenCrateError(f"{repository} resolved to {head}, expected {commit}")
    subtree = clone.joinpath(*PurePosixPath(subpath).parts)
    if subtree.is_symlink() or not subtree.is_dir():
        raise TokenCrateError(f"{repository}@{commit[:12]} has no directory at {subpath}")
    # An untrusted checkout could point an intermediate component outside the
    # clone through a symbolic link; the skill must live inside the clone.
    if not subtree.resolve().is_relative_to(clone.resolve()):
        raise TokenCrateError(f"{repository}@{commit[:12]}: {subpath} leaves the repository through a symbolic link")
    return subtree


# --- Tree digests ------------------------------------------------------------


def tree_digest(root: Path) -> str:
    """SHA-256 over sorted `<file sha256>  <relative path>` lines; symlinks are rejected."""
    entries: list[str] = []
    for directory, directory_names, file_names in os.walk(root, followlinks=False):
        directory_names.sort()
        for name in sorted(file_names):
            path = Path(directory) / name
            if path.is_symlink():
                raise TokenCrateError(f"skills must not contain symbolic links: {path.relative_to(root)}")
            if not path.is_file():
                raise TokenCrateError(f"skills must contain regular files only: {path.relative_to(root)}")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries.append(f"{digest}  {path.relative_to(root).as_posix()}\n")
        for name in list(directory_names):
            if (Path(directory) / name).is_symlink():
                raise TokenCrateError(
                    f"skills must not contain symbolic links: {Path(directory, name).relative_to(root)}"
                )
    if not entries:
        raise TokenCrateError(f"skill directory is empty: {root}")
    return hashlib.sha256("".join(entries).encode("utf-8")).hexdigest()


def validate_skill_document(root: Path, expected_name: str) -> None:
    skill_file = root / "SKILL.md"
    if not skill_file.is_file():
        raise TokenCrateError(f"skill {expected_name} has no SKILL.md")
    # Line by line, as link_skill in services/agents/entrypoint.sh reads it.
    lines = [line.removesuffix("\r") for line in skill_file.read_text(encoding="utf-8", errors="replace").split("\n")]
    closing = next((index for index, line in enumerate(lines) if index and line.rstrip() == "---"), 0)
    if lines[0] != "---":
        raise TokenCrateError(f"skill {expected_name}: SKILL.md must start with YAML frontmatter")
    if not closing:
        raise TokenCrateError(f"skill {expected_name}: SKILL.md frontmatter is not closed")
    frontmatter = lines[1:closing]
    declared = next((line.removeprefix("name:").strip() for line in frontmatter if line.startswith("name:")), "")
    if re.sub(r"^['\"]|['\"]$", "", declared) != expected_name:
        raise TokenCrateError(f"skill {expected_name}: SKILL.md frontmatter name must equal the directory name")
    if not any("description:" in line for line in frontmatter):
        raise TokenCrateError(f"skill {expected_name}: SKILL.md frontmatter needs a description")


# --- Selection -----------------------------------------------------------------


@dataclass(frozen=True)
class Selection:
    """What a start links: `<source>/<skill>` references in order, the
    ones that came in only through `requires`, each with the skill that
    requires it, each skill a feature names with that feature, and the
    ones the settings or flags named."""

    references: tuple[str, ...]
    added: tuple[str, ...] = ()
    required_by: tuple[tuple[str, str], ...] = ()
    by_feature: tuple[tuple[str, str], ...] = ()
    typed: tuple[str, ...] = ()

    def origin(self, reference: str, subject: str = "it") -> str:
        """How the reference got into the selection, for a refusal: what
        to leave out so that `subject` (the reference) goes too."""
        parent = dict(self.required_by).get(reference)
        if parent:
            return f"{parent} requires {subject}; {self.origin(parent, parent)}"
        typed = f"leave {subject} out of the selection (--skills, --skill-sets, --stack, LLM_SKILLS, LLM_SKILL_SETS)"
        named = [feature for selected, feature in self.by_feature if selected == reference]
        if not named:
            return typed
        listed = ", ".join(named)
        features = (
            f"the {listed} feature selects {subject}; leave {listed} out of the feature selection"
            if len(named) == 1
            else f"the features {listed} select {subject}; leave them out of the feature selection"
        )
        return f"{features}, and {typed}" if reference in self.typed else features

    @property
    def value(self) -> str:
        return ",".join(self.references)


def find(sources: dict[str, Source], private: list[str], reference: str) -> str:
    """The `<source>/<skill>` a selection entry names. A bare name must be
    unique across the sources and the private skills."""
    if "/" in reference:
        source, name = reference.split("/", 1)
        if source == LOCAL:
            if name not in private:
                raise TokenCrateError(f"no private skill {name} below LLM_LOCAL_SKILLS_DIR")
            return reference
        if source not in sources:
            raise TokenCrateError(f"unknown skill source: {source} (run: bash bin/tokencrate skills list)")
        if sources[source].skill(name) is None:
            raise TokenCrateError(f"skill source {source} pins no skill {name} (run: bash bin/tokencrate skills list)")
        return reference
    matches = [f"{source.name}/{reference}" for source in sources.values() if source.skill(reference) is not None]
    if reference in private:
        matches.append(f"{LOCAL}/{reference}")
    if not matches:
        raise TokenCrateError(f"unknown skill: {reference} (run: bash bin/tokencrate skills list)")
    if len(matches) > 1:
        raise TokenCrateError(f"skill {reference} is in several sources; name one: {', '.join(matches)}")
    return matches[0]


def resolve(
    sources: dict[str, Source],
    sets: dict[str, SkillSet],
    private: list[str],
    skills_value: str,
    sets_value: str,
    feature_skills: dict[str, tuple[str, ...]] | None = None,
) -> Selection:
    """The skills a start links: the members of the named skill sets, then
    the named skills, then the skills of `feature_skills` (feature name ->
    its `skills` entries), then every skill they require, each once. Two
    different skills with one name are refused: the agents know a skill by
    its name, so one would hide the other."""
    requested: list[str] = []
    for set_name in parse_list(sets_value, "skill set"):
        if set_name not in sets:
            raise TokenCrateError(f"unknown skill set: {set_name} (run: bash bin/tokencrate skill-sets list)")
        for member in sets[set_name].skills:
            try:
                requested.append(find(sources, private, member))
            except TokenCrateError as error:
                raise TokenCrateError(f"skill set {set_name}: {error}") from None
    for reference in parse_list(skills_value, "skill", REFERENCE_RE):
        requested.append(find(sources, private, reference))
    typed = list(dict.fromkeys(requested))
    selected = list(typed)
    by_feature: list[tuple[str, str]] = []
    for feature, entries in (feature_skills or {}).items():
        for entry in entries:
            try:
                reference = find(sources, private, entry)
            except TokenCrateError as error:
                raise TokenCrateError(f"feature {feature}: {error}") from None
            by_feature.append((reference, feature))
            if reference not in selected:
                selected.append(reference)
    added: list[str] = []
    required_by: list[tuple[str, str]] = []
    index = 0
    while index < len(selected):
        source, name = selected[index].split("/", 1)
        if source != LOCAL:
            for required in sources[source].skill(name).requires:
                reference = f"{source}/{required}"
                if reference not in selected:
                    selected.append(reference)
                    added.append(reference)
                    required_by.append((reference, selected[index]))
        index += 1
    selection = Selection(tuple(selected), tuple(added), tuple(required_by), tuple(by_feature), tuple(typed))
    by_name: dict[str, str] = {}
    for reference in selected:
        name = reference.split("/", 1)[1]
        if name in by_name:
            raise TokenCrateError(
                f"two selected skills are named {name}: {by_name[name]} and {reference}; "
                f"select one: {selection.origin(reference, reference)}"
            )
        by_name[name] = reference
    return selection


def check_private(selection: Selection, local_dir: Path) -> None:
    """The selected private skills pass the frontmatter rule fetched skills
    pass, so the container never refuses what the host accepted."""
    for reference in selection.references:
        source, name = reference.split("/", 1)
        if source == LOCAL:
            validate_skill_document(local_dir / name, name)


def state(target: Path, skill: Skill) -> str:
    """The skill's fetched copy below target: ready, outdated (another
    digest), missing, or a conflict."""
    return installed_state(target / skill.source / skill.name, skill)


@contextlib.contextmanager
def fetch_lock(target: Path) -> Iterator[None]:
    """One fetch at a time per skills directory: parallel starts that lack
    the same skill would otherwise swap the same directory."""
    with open(target / LOCK_NAME, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def ensure(sources: dict[str, Source], selection: Selection, target: Path) -> None:
    """Make every selected skill present: a missing one is fetched now; a
    copy at another digest is used with a warning, so a start never needs
    the network for a skill it has; a missing skill whose fetch fails
    refuses the start, naming the skill."""

    def outdated(reference: str, source_name: str) -> None:
        warn(f"skill {reference} is not at its pin; run: bash bin/tokencrate skills fetch {source_name}")

    # A first look without the lock; anything but ready or another digest
    # is looked at again under it, since a `skills fetch` may be swapping
    # that directory right now.
    pending: list[tuple[Source, Skill]] = []
    for reference in selection.references:
        source_name, name = reference.split("/", 1)
        if source_name == LOCAL:
            continue
        source = sources[source_name]
        skill = source.skill(name)
        current = state(target, skill)
        if current == "different-digest":
            outdated(reference, source_name)
        elif current != "ready":
            pending.append((source, skill))
    if not pending:
        return
    target.mkdir(parents=True, exist_ok=True)
    with fetch_lock(target):
        for source, skill in pending:
            current = state(target, skill)
            if current == "ready":
                continue
            if current == "different-digest":
                outdated(skill.reference, source.name)
                continue
            if current.startswith("conflict"):
                raise TokenCrateError(f"skill {skill.reference}: {current}; move it aside and retry")
            print(f"Fetching skill {skill.reference} ({source.commit[:12]})", flush=True)
            try:
                install(source, skill, target)
            except TokenCrateError as error:
                raise TokenCrateError(
                    f"skill {skill.reference} is not fetched and the fetch failed ({error}); "
                    f"retry with: bash bin/tokencrate skills fetch {source.name}, or "
                    f"{selection.origin(skill.reference)}"
                ) from None


# --- Actions -----------------------------------------------------------------


def installed_state(destination: Path, skill: Skill) -> str:
    if destination.is_symlink():
        return "conflict (symlink)"
    if not destination.exists():
        return "missing"
    if not destination.is_dir():
        return "conflict (not a directory)"
    try:
        if not any(destination.iterdir()):
            # An empty directory holds nothing to keep: a fetch fills it.
            return "missing"
        digest = tree_digest(destination)
    except FileNotFoundError:
        # A fetch in another process swaps the skill right now; `ensure`
        # looks again under the lock.
        return "missing"
    except TokenCrateError:
        return "conflict (unsafe entries)"
    if digest != skill.sha256:
        return "different-digest"
    return "ready"


def install(source: Source, skill: Skill, target: Path) -> None:
    """Check out one skill at the source's commit, verify its digest and
    frontmatter in a staging directory, and swap it into place with one
    rename; the previous copy survives as `.<name>.previous` until the swap
    has succeeded."""
    source_dir = target / source.name
    if source_dir.is_symlink():
        raise TokenCrateError(f"skill source directory must not be a symlink: {source_dir}")
    destination = source_dir / skill.name
    # Stage below the source directory when it exists, otherwise below
    # target, and create the source directory only for a verified skill:
    # a fetch that fails on its first skill leaves nothing behind.
    staging_parent = source_dir if source_dir.is_dir() else target
    with tempfile.TemporaryDirectory(prefix=".tokencrate-skill-", dir=staging_parent) as raw_workdir:
        workdir = Path(raw_workdir)
        subtree = checkout_subtree(source.repository, source.commit, skill.path, workdir)
        staged = workdir / "staged"
        shutil.copytree(subtree, staged, symlinks=True)
        digest = tree_digest(staged)
        if digest != skill.sha256:
            raise TokenCrateError(
                f"{skill.reference}: tree digest {digest} does not match the pinned "
                f"{skill.sha256}; review the upstream change before updating the manifest"
            )
        validate_skill_document(staged, skill.name)
        source_dir.mkdir(parents=True, exist_ok=True)
        backup = source_dir / f".{skill.name}.previous"
        if backup.exists():
            shutil.rmtree(backup)
        if destination.exists():
            destination.replace(backup)
        staged.replace(destination)
        if backup.exists():
            shutil.rmtree(backup)


def fetch(selected: list[Source], target: Path, *, verify_only: bool) -> int:
    """Install every skill of the selected sources below target, or with
    verify_only report each skill's state; the result is 1 when any skill
    is not ready. A fetch of a whole source also removes the skill
    directories its manifest no longer names."""
    if target.is_symlink():
        raise TokenCrateError(f"skills target must not be a symlink: {target}")
    if not target.is_dir():
        raise TokenCrateError(f"skills directory does not exist: {target}")
    result = 0
    with contextlib.ExitStack() as stack:
        if not verify_only:
            stack.enter_context(fetch_lock(target))
        for source in selected:
            source_dir = target / source.name
            if source_dir.is_symlink():
                raise TokenCrateError(f"skill source directory must not be a symlink: {source_dir}")
            print(f"{source.name}: {source.description}")
            for skill in source.skills:
                current = state(target, skill)
                if current == "ready":
                    print(f"  {skill.name}: ready ({source.commit[:12]})")
                    continue
                if verify_only:
                    print(f"  {skill.name}: {current} ({source.commit[:12]})")
                    result = 1
                    continue
                if current.startswith("conflict"):
                    raise TokenCrateError(f"{skill.reference}: {current}; move it aside and retry")
                install(source, skill, target)
                print(f"  {skill.name}: fetched ({source.commit[:12]}, {source.license})")
            if not verify_only and source_dir.is_dir():
                declared = {skill.name for skill in source.skills}
                for path in source_dir.iterdir():
                    if (
                        path.name not in declared
                        and not path.name.startswith(".")
                        and not path.is_symlink()
                        and path.is_dir()
                    ):
                        shutil.rmtree(path)
                        print(f"  {path.name}: removed (not in the manifest)")
    return result
